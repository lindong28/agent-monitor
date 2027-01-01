"""Synthetic Kimi protocol fixtures; no CLI, auth store, or network."""

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_monitor.accounts import client_process, kimi_client as kimi


def envelope(data):
    return {"code": 0, "msg": "success", "data": data, "request_id": "synthetic-request"}


class KimiClientTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="kimi-synthetic-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "kimi"
        self.home.mkdir()
        self.policy = self.root / "absent-system-policy"
        self.policy_patch = patch.object(kimi, "managed_policy_root", return_value=self.policy)
        self.policy_patch.start()
        self.addCleanup(self.policy_patch.stop)

    def write_session(self, data, *, legacy=False, name="session-1"):
        folder = self.home / "sessions" / "project-1" / name
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / "session-meta" if legacy else folder
        target.mkdir(exist_ok=True)
        path = target / "state.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_identity_does_not_read_credentials(self):
        with patch.object(Path, "open", side_effect=AssertionError("no auth reads")):
            self.assertIsNone(kimi.identity(self.home))

    def test_only_verified_actions_accept_a_new_release(self):
        with patch.object(client_process, "child") as child:
            def accepts(action, version, status=0):
                child.return_value.__enter__.return_value.read.return_value = (status, version + "\n", "")
                return client_process.verified_version(Path("/fixture/kimi"), kimi, self.root,
                                                       time.monotonic() + 10, threading.Event(), action=action)

            for action in ("login", "quota", "send", "launch"):
                with self.subTest(action=action):
                    self.assertTrue(accepts(action, "2.11.0"))
                    self.assertTrue(accepts(action, "2.12.0"))
                    self.assertFalse(accepts(action, "2.12.0", status=1))
                    self.assertFalse(accepts(action, "2.12.0-preview"))
                    with patch.dict(kimi.ACTION_VERSIONS, {"quota": ("2.99.0",)}):
                        self.assertEqual(accepts(action, "2.99.0"), action == "quota")

    def test_regions_and_native_environment_are_separate(self):
        for region, suffix in (("mainland-cn", "com"), ("global", "ai")):
            with self.subTest(region=region):
                env = kimi.environment(self.home, managed=True, region=region)
                native = kimi.native_environment(self.home, region=region)
                self.assertEqual(env["KIMI_CODE_HOME"], str(self.home))
                self.assertEqual(env["KIMI_CODE_OAUTH_HOST"], f"https://auth.kimi.{suffix}")
                self.assertEqual(env["KIMI_LOOP_MAX_ATTEMPTS_PER_STEP"], "1")
                self.assertEqual(env["KIMI_CODE_MODEL_CATALOG_REFRESH_ON_START"], "0")
                self.assertEqual(env["KIMI_CODE_MODEL_CATALOG_REFRESH_INTERVAL_MS"], "0")
                self.assertNotIn("KIMI_DISABLE_CRON", native)
                self.assertEqual(kimi.environment(self.home, managed=False, region=region), native)
                self.assertEqual(kimi.origins("quota", region=region),
                                 (f"https://auth.kimi.{suffix}", f"https://api.kimi.{suffix}"))
                self.assertEqual(kimi.origins("login", region=region), kimi.origins("quota", region=region))
                self.assertEqual(kimi.origins("send", region=region), (f"https://api.kimi.{suffix}",))
                self.assertNotIn("HTTP_PROXY", env)
        with self.assertRaises(ValueError):
            kimi.environment(self.home, managed=True, region="guess")

    def test_noninteractive_usage_is_never_submitted(self):
        for action, message in (("quota", ""), ("login", ""), ("send", "/usage"), ("send", " /goal hi")):
            with self.subTest(action=action, message=message), self.assertRaises(ValueError):
                kimi.command(action, self.home, model="kimi-code/model", message=message,
                             operation_id="synthetic", region="global")

    def test_prepare_and_send_are_tool_free_and_explicit_model(self):
        work = self.root / "work"
        work.mkdir()
        kimi.prepare("send", self.home, work)
        args = kimi.command("send", self.home, model="kimi-code/model", message="Reply OK",
                            operation_id="synthetic", region="global")
        agent = work / args[args.index("--agent-file") + 1]
        self.assertIn("tools: []\nsubagents: []", agent.read_text())
        self.assertEqual(list((work / args[args.index("--skills-dir") + 1]).iterdir()), [])
        self.assertEqual(args[-2:], ("--model", "kimi-code/model"))
        self.assertNotIn("--continue", args)
        self.assertNotIn("--session", args)
        self.assertNotIn("--auto", args)
        with self.assertRaises(FileExistsError):
            kimi.prepare("send", self.home, work)
        with self.assertRaises(ValueError):
            kimi.command("send", self.home, model="", message="Reply OK",
                         operation_id="synthetic", region="global")

    def test_prepare_never_follows_existing_file_symlink(self):
        work = self.root / "work"
        work.mkdir()
        victim = self.root / "keep"
        victim.write_text("unchanged")
        (work / "agent-monitor-kimi.md").symlink_to(victim)
        with self.assertRaises(FileExistsError):
            kimi.prepare("send", self.home, work)
        self.assertEqual(victim.read_text(), "unchanged")

    def test_empty_and_completed_history_are_safe(self):
        self.assertIsNone(kimi.service_preflight(self.home))
        self.write_session({"custom": {}, "lastPrompt": "must not be reported"})
        for index, status in enumerate(("ready", "local", "stopped", "failed")):
            self.write_session({"custom": {"worktree": {"setup": {"status": status}}}},
                               legacy=index % 2 == 0, name=f"session-{index + 2}")
        self.assertIsNone(kimi.service_preflight(self.home))
        self.assertIsNone(kimi.unavailable("quota", self.home, managed=True))

    def test_running_worktree_blocks_before_server_start(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                self.write_session({"custom": {"worktree": {"setup": {"status": "running"}}}},
                                   legacy=legacy, name=f"active-{legacy}")
                reason = kimi.unavailable("quota", self.home, managed=True)
                self.assertIn("中断", reason)
        self.assertIsNone(kimi.unavailable("launch", self.home, managed=True))

    def test_held_work_blocks_but_failed_held_work_does_not(self):
        metadata = {"custom": {"worktree": {"setup": {"status": "ready"},
                                             "held_prompt": {"content": "never expose"}}}}
        self.write_session(metadata)
        self.assertIn("挂起", kimi.service_preflight(self.home))
        metadata["custom"]["worktree"]["held_prompt"]["failure"] = {"code": 1, "msg": "private"}
        self.write_session(metadata)
        self.assertIsNone(kimi.service_preflight(self.home))

    def test_unknown_and_symlink_metadata_are_not_trusted(self):
        state = self.write_session({"custom": {"worktree": {"setup": {"status": "new-status"}}}})
        self.assertIn("无法核实", kimi.service_preflight(self.home))
        state.unlink()
        state.symlink_to(self.root / "missing")
        self.assertIn("无法核实", kimi.service_preflight(self.home))
        state.unlink()
        state.write_text("{ malformed secret-data")
        reason = kimi.service_preflight(self.home)
        self.assertIn("无法核实", reason)
        self.assertNotIn("secret-data", reason)

    def test_session_index_must_stay_inside_managed_home(self):
        state = self.write_session({"custom": {}})
        index = self.home / "session_index.jsonl"
        index.write_text(json.dumps({"sessionDir": str(state.parent), "sessionId": "session-1",
                                     "workDir": "/do-not-read"}) + "\n")
        self.assertIsNone(kimi.service_preflight(self.home))
        index.write_text(json.dumps({"sessionDir": "/outside/private/session"}))
        self.assertIn("无法核实", kimi.service_preflight(self.home))

    def test_oversized_metadata_is_bounded(self):
        state = self.write_session({})
        state.write_bytes(b" " * (kimi._MAX_METADATA_BYTES + 1))
        self.assertIn("无法核实", kimi.service_preflight(self.home))

    def test_shared_native_and_managed_policy_guards(self):
        self.assertIsNotNone(kimi.unavailable("send", self.home, managed=False))
        self.assertIsNone(kimi.unavailable("send", self.home, managed=True))
        self.policy.mkdir()
        self.assertIsNone(kimi.unavailable("send", self.home, managed=True))
        (self.policy / "config.toml").touch()
        self.assertIn("组织策略", kimi.unavailable("send", self.home, managed=True))
        self.assertIsNone(kimi.unavailable("launch", self.home, managed=False))

    def boot(self, **changes):
        return json.dumps({"origin": "http://127.0.0.1:34991",
                           "ws_url": "ws://127.0.0.1:34991/api/v1/ws",
                           "token": "A" * 43, "kimi_agent_protocol_version": "1.0.0",
                           **changes})

    def test_service_is_ephemeral_authenticated_loopback(self):
        args = kimi.service_command()
        self.assertIn("--json", args)
        self.assertIn("--no-open", args)
        self.assertEqual(args[-4:], ("--host", "127.0.0.1", "--port", "0"))
        self.assertNotIn("--dangerous-bypass-auth", args)
        self.assertEqual(kimi.service_endpoint(self.boot()),
                         (34991, {"Authorization": "Bearer " + "A" * 43}))

    def test_service_refuses_untrusted_addresses_and_missing_auth(self):
        for changes in ({"origin": "http://example.com:34991"},
                        {"origin": "http://127.0.0.1.evil:34991"},
                        {"origin": "http://user@127.0.0.1:34991"},
                        {"origin": "http://127.0.0.1:0"},
                        {"origin": "http://127.0.0.1:34991/?token=x"},
                        {"origin": 123}, {"origin": []},
                        {"ws_url": "ws://evil/api/v1/ws"}, {"token": ""},
                        {"token": "A" * 42 + "\n"}, {"kimi_agent_protocol_version": "2.0"}):
            with self.subTest(changes=changes):
                self.assertIsNone(kimi.service_endpoint(self.boot(**changes)))
        self.assertIsNone(kimi.service_endpoint("not JSON"))

    def test_local_route_allowlist_and_regions(self):
        for region in kimi.REGIONS:
            self.assertEqual(kimi.local_request("login", region),
                             ("POST", "/api/v1/oauth/login", {"provider": kimi.PROVIDER, "region": region}))
            for action, method, tail in (("login_poll", "GET", "login"),
                                        ("login_cancel", "DELETE", "login"),
                                        ("identity", "GET", "userinfo"), ("quota", "GET", "usage")):
                with self.subTest(region=region, action=action):
                    self.assertEqual(kimi.local_request(action, region),
                                     (method, f"/api/v1/oauth/{tail}?provider=managed%3Akimi-code", None))
        self.assertEqual(kimi.local_request("model", "global"), ("GET", "/api/v1/providers", None))
        with self.assertRaises(ValueError):
            kimi.local_request("send", "global")

    def flow(self, **changes):
        return {"provider": kimi.PROVIDER, "flow_id": "fixture-flow", "status": "pending",
                "verification_uri_complete": "https://auth.kimi.com/device?user_code=TEST-ONLY",
                "user_code": "TEST-ONLY", "expires_at": "2030-01-01T00:00:00Z", **changes}

    def test_login_lifecycle_and_identity_recheck_requirement(self):
        for action in ("login", "login_poll"):
            pending = kimi.local_result(action, 200, envelope(self.flow()))
            self.assertEqual(pending["status"], "pending")
            self.assertEqual(set(pending["challenge"]), {"url", "code"})
            completed = kimi.local_result(action, 200, envelope(self.flow(status="authenticated")))
            self.assertEqual(completed["status"], "completed")
            self.assertNotIn("identity", completed)
            for status in ("expired", "denied", "cancelled"):
                self.assertEqual(kimi.local_result(action, 200, envelope(self.flow(status=status)))["status"], "failed")
        self.assertEqual(kimi.local_result("login_cancel", 200,
                                          envelope({"cancelled": True, "status": "cancelled"}))["status"], "completed")

    def test_challenge_cannot_echo_arbitrary_secrets_or_redirects(self):
        for url in ("https://evil.example/device", "http://auth.kimi.com/device",
                    "https://auth.kimi.com.evil/device", "https://auth.kimi.com/device?token=secret",
                    "https://user:secret@auth.kimi.com/device", "https://auth.kimi.com/device#secret"):
            result = kimi.local_result("login", 200, envelope(self.flow(verification_uri_complete=url)))
            self.assertEqual(result["status"], "unknown")
            self.assertNotIn("secret", json.dumps(result))
        self.assertIsNone(kimi.challenge("untrusted CLI diagnostic"))
        self.assertEqual(kimi.local_result("login", 200, envelope(self.flow(status=[])))["status"], "unknown")

    def test_identity_whitelist_and_separate_profile_region_semantics(self):
        info = {"userId": "user-fixture", "region": "CN", "email": "fixture@example.test",
                "phone": {"number": "private"}, "access_token": "private", "bio": "private"}
        result = kimi.local_result("identity", 200, envelope({"kind": "ok", "userInfo": info}), region="mainland-cn")
        self.assertEqual(result["identity"], {"account_id": "user-fixture", "service": "kimi-code",
                                              "region": "mainland-cn", "email": "fixture@example.test"})
        self.assertNotIn("private", json.dumps(result))
        del info["userId"]
        self.assertEqual(kimi.local_result("identity", 200, envelope({"kind": "ok", "userInfo": info}))["status"], "unknown")

    def test_quota_uses_only_official_numeric_windows(self):
        usages = {"limit5h": {"usedRatio": 0.25, "resetAt": "2030-01-01T00:00:00Z"},
                  "limit7d": {"usedRatio": 1}, "monthTotal": {"usedRatio": 0},
                  "monthCode": {"usedRatio": "0.3", "resetAt": "2030-01-01T00:00:00"}}
        result = kimi.local_result("quota", 200, envelope({"kind": "ok", "quota": {"usages": usages}}))
        self.assertEqual([window["remaining"] for window in result["windows"]], [75, 0, 100, None])
        self.assertIsNone(result["windows"][-1]["reset_at"])
        self.assertNotIn("allowed", result)
        for value in (-1, 1.1, 10 ** 999, float("nan"), float("inf"), True, None):
            usages["limit5h"]["usedRatio"] = value
            result = kimi.local_result("quota", 200, envelope({"kind": "ok", "quota": {"usages": usages}}))
            self.assertIsNone(result["windows"][0]["remaining"])

    def provider(self, region="global", **changes):
        suffix = "ai" if region == "global" else "com"
        return {"id": kimi.PROVIDER, "type": "kimi", "base_url": f"https://api.kimi.{suffix}/coding/v1",
                "has_api_key": False, "status": "connected", "default_model": "kimi-code/model",
                "models": ["kimi-code/model"], **changes}

    def test_model_is_bound_to_official_oauth_provider_and_region(self):
        for region in kimi.REGIONS:
            result = kimi.local_result("model", 200, envelope({"items": [self.provider(region)]}), region=region)
            self.assertEqual(result["model"], "kimi-code/model")
        for changes in ({"id": "other"}, {"type": "openai"}, {"base_url": "https://other/v1"}, {"has_api_key": True},
                        {"api_key_env": "SECRET"}, {"registry": {}}, {"status": "unconfigured"},
                        {"default_model": "unbound"}, {"models": []}):
            result = kimi.local_result("model", 200, envelope({"items": [self.provider(**changes)]}), region="global")
            self.assertEqual(result["status"], "unknown")
            self.assertNotIn("SECRET", json.dumps(result))
        self.assertEqual(kimi.local_result("model", 200, envelope({"items": [self.provider()]}))["status"], "unknown")

    def test_preflight_envelope_cannot_hide_a_refusal(self):
        for kind in ("identity", "model", "quota"):
            for status in (401, 403, 429, 503):
                data = {"kind": "error", "status": status, "message": "private", "items": [self.provider()]}
                got = kimi.local_result(kind, 200, envelope(data), region="global")
                self.assertEqual(got, kimi.local_result(kind, status, {}))
                self.assertEqual(got["scope"], "account" if status == 401 else "shared")
                self.assertNotIn("private", got["reason"])

    def test_failures_do_not_echo_raw_messages_and_unknown_is_not_zero(self):
        for status in (401, 403, 429, 500):
            result = kimi.local_result("quota", status, {"message": "secret"})
            self.assertEqual(result["status"], "failed")
            self.assertNotIn("secret", json.dumps(result))
            self.assertNotIn("windows", result)
        for payload in ({}, [], envelope(None), {"code": True, "data": {}},
                        envelope({"kind": "ok", "quota": {"usages": {}}})):
            self.assertEqual(kimi.local_result("quota", 200, payload)["status"], "unknown")

    def transcript(self, *records):
        return "\n".join(json.dumps(record) for record in records)

    def test_send_requires_terminal_receipt_and_no_tool_calls(self):
        assistant = {"role": "assistant", "content": "synthetic reply"}
        receipt = {"role": "meta", "type": "session.resume_hint", "session_id": "session-fixture"}
        good = self.transcript(assistant, receipt)
        self.assertEqual(kimi.result("send", 0, good, "")["status"], "completed")
        self.assertNotIn("attempts", kimi.result("send", 0, good, ""))
        for stdout in ("", self.transcript(assistant), self.transcript(receipt), good + "\n{",
                       self.transcript({**assistant, "tool_calls": [{"name": "Shell"}]}, receipt),
                       self.transcript(assistant, receipt, {"role": "tool", "content": "result"})):
            self.assertEqual(kimi.result("send", 0, stdout, "private")["status"], "unknown")
        self.assertEqual(kimi.result("send", 1, good, "private")["status"], "failed")
        self.assertNotIn("private", json.dumps(kimi.result("send", 1, good, "private")))


if __name__ == "__main__":
    unittest.main()
