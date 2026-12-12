"""Audited client upgrades keep the scheduled quota entry and safety budget."""
import json
import unittest
from unittest import mock

from agent_monitor import diagnostics
from agent_monitor.quota import codex_quota, quota_unavailable as policy
from tests import test_quota_503 as fixture


class Codex01773ScheduledTests(fixture.TransportRecheckTests):
    """Apply the established scheduled-reader counterexamples to the new client."""
    def setUp(self):
        super().setUp()
        self.set_version("0.177.3")
        shim = self.root / ".local/libexec/agent-shims/codex"
        source = shim.read_text()
        old = 'argument.startswith("chatgpt_base_url=")'
        self.assertEqual(source.count(old), 1)
        source = source.replace(old, 'argument.split("=", 1)[0] in ("chatgpt_base_url", "model_provider")')
        source = source.replace('session["chatgpt_base_url"] =', 'session[argument.split("=", 1)[0]] =')
        shim.write_text(source)

    def set_version(self, version):
        client = json.loads(self.client.read_text())
        client["initialize"]["userAgent"] = "agent_monitor/" + version + " (fixture)"
        self.client.write_text(json.dumps(client))

    def eligible_transport_pause(self):
        policy.change_transport(self.root, "enable")
        state = self.pause_after_first_read()
        facts = state["pause"]["failure"]
        self.assertIs(facts.get("official_quota_transport"), True)
        self.assertEqual(facts.get("transport_client_version"), "0.177.3")
        self.assertEqual(facts.get("transport_credential_sha256"), codex_quota.credential_digest(self.auth))
        self.assertEqual(facts.get("quota_egress_sha256"), self.batch.quota_egress[1])
        return state

    def test_changed_provider_below_pin_blocks_delayed_rpc(self):
        state = self.eligible_transport_pause()
        self.due(state)
        self.successful_response()
        client = json.loads(self.client.read_text())
        client["fixtureUserConfig"]["model_provider"] = "custom"
        self.client.write_text(json.dumps(client))
        self.assert_still_paused(state)

    def test_custom_original_provider_never_creates_delayed_permission(self):
        client = json.loads(self.client.read_text())
        client["fixtureUserConfig"]["model_provider"] = "custom"
        self.client.write_text(json.dumps(client))
        policy.change_transport(self.root, "enable")
        state = self.pause_after_first_read()
        self.assertNotIn("transport_client_version", state["pause"]["failure"])
        self.due(state)
        self.successful_response()
        self.assert_still_paused(state)

    def test_enabled_runtime_before_probe_blocks_delayed_rpc(self):
        state = self.eligible_transport_pause()
        self.due(state)
        self.successful_response()
        client = json.loads(self.client.read_text())
        client["experimentalFeature/list"]["data"][0]["enabled"] = True
        self.client.write_text(json.dumps(client))
        self.assert_still_paused(state)

    def test_legacy_supported_version_does_not_reconstruct_missing_bindings(self):
        state = self.eligible_transport_pause()
        pause = state["pause"]
        for key in ("transport_credential_sha256", "quota_egress_sha256"):
            with self.subTest(missing=key):
                missing = {**pause, "failure": {k: v for k, v in pause["failure"].items() if k != key}}
                status = policy.transport_status(self.root, missing, self.account, None, self.auth)
                self.assertEqual(status["state"], "insufficient_evidence")

    def test_unaudited_versions_have_explicit_status_and_no_permission(self):
        policy.change_transport(self.root, "enable")
        for version in ("0.178.0", "0.179.1"):
            with self.subTest(version=version):
                failure = {"rpc_code": -32603, "rpc_message": fixture.WIRE_TRANSPORT,
                           "client_version": "agent_monitor/" + version + " (fixture)"}
                pause = {"failure": failure}
                status = policy.transport_status(self.root, pause, self.account, None, self.auth)
                self.assertEqual(status, {"grant": "enabled", "state": "unsupported_client", "client_version": version})
                failure.update(official_quota_transport=True, transport_credential_sha256="a"*64,
                               transport_client_version=version)
                safe = diagnostics.safe_failure(failure)
                self.assertEqual(safe["transport_client_version"], version)
                self.assertFalse(policy.transport_failure(safe))
                self.assertFalse(policy.eligible(pause, self.account, None, self.auth, self.root))
                pause["probe_attempt"] = {"id": "spent"}
                self.assertEqual(policy.transport_status(self.root, pause, self.account, None, self.auth)["state"], "spent")
        policy.change_transport(self.root, "revoke")
        self.assertEqual(policy.transport_status(self.root, {"failure": failure}, self.account, None, self.auth)["state"], "disabled")


class ProviderConfigurationTests(unittest.TestCase):
    def test_original_layers_and_effective_provider_are_both_required(self):
        for original in (None, "openai", "custom"):
            for effective in (None, "openai", "custom"):
                with self.subTest(original=original, effective=effective):
                    response = {"config": {"chatgpt_base_url": codex_quota.OFFICIAL_BACKEND, "model_provider": effective},
                                "layers": [{"name": {"type": "sessionFlags"}, "config": {
                                    "chatgpt_base_url": codex_quota.OFFICIAL_BACKEND, "model_provider": effective}},
                                           {"name": {"type": "user"}, "config": {"model_provider": original}}]}
                    self.assertEqual(codex_quota.transport_config_ready(response, pinned=True, provider_bound=True),
                                     original in (None, "openai") and effective == "openai")

    def test_unknown_or_missing_client_facts_remain_insufficient(self):
        for client in (None, "unstructured output", "other/0.178.0", "agent_monitor/not-a-version"):
            with mock.patch.object(policy, "transport_enabled", return_value=True):
                result = policy.transport_status(None, {"failure": {"rpc_code": -32603,
                    "rpc_message": fixture.WIRE_TRANSPORT, "client_version": client}}, None, None, None)
            self.assertEqual(result["state"], "insufficient_evidence")
