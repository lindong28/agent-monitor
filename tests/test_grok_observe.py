"""Grok's own ACP extensions, with no real login, provider or user sessions."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from agent_monitor.accounts import grok_observe as probe


AUTH = dict(email="a@example.org", principalId="user1", teamId="team1", methodId="browser",
            principalType="person", teamBlockedReasons=[])
EXPECTED = ("user1", "team1", "a@example.org")


def plan(**changes):
    today = datetime.now(timezone.utc)
    period = dict(type="USAGE_PERIOD_TYPE_WEEKLY", start=(today - timedelta(days=4)).isoformat(),
                  end=(today + timedelta(days=3)).isoformat())
    config = dict(creditUsagePercent=36.75, currentPeriod=period, isUnifiedBillingUser=True)
    config.update(changes)
    return dict(config=config)


class ObserveTests(unittest.TestCase):
    def test_current_allowance_only(self):
        now = datetime.now(timezone.utc)
        row = probe.plan_window(plan(), now)
        self.assertEqual((row["remaining"], row["unit"], row["label"]), (63.25, "percent", "每周套餐额度"))
        for value, expected in ((0, 100), (100, 0), (42.5, 57.5)):
            self.assertEqual(probe.plan_window(plan(creditUsagePercent=value), now)["remaining"], expected)
        window = plan()["config"]["currentPeriod"]
        for value in (None, {}, dict(error="bad", **plan()), dict(partialFailure=True, **plan()),
                      plan(isUnifiedBillingUser=False), plan(isUnifiedBillingUser=None),
                      plan(currentPeriod=dict(window, type="unknown")),
                      plan(currentPeriod=dict(window, end=now.isoformat())),
                      plan(currentPeriod=dict(window, start="not-a-time")),
                      plan(currentPeriod=dict(window, end=(now+timedelta(days=20)).isoformat())),
                      *(plan(creditUsagePercent=x) for x in (None, "1", True, -1, 101, float("nan")))):
            self.assertIsNone(probe.plan_window(value, now), value)

    def test_only_fixed_protocol_and_bound_subject(self):
        class Child:
            def __init__(self, sink, values):
                self.stdin, self.sink, self.values = self, sink, values
                self.sent = []

            def write(self, raw):
                req = json.loads(raw)
                self.sent.append(req["method"])
                i = req["id"]
                os.write(self.sink, b'{"jsonrpc":"2.0","method":"notification"}\n')
                response = dict(jsonrpc="2.0", id=i, result=self.values[i - 1])
                os.write(self.sink, json.dumps(response).encode() + b"\n")

            def flush(self):
                pass

        for expected, changes, count in ((None, {}, 3), (EXPECTED, {}, 4),
                                         (EXPECTED, {"teamId": "team2"}, 4),
                                         (EXPECTED, {"principalId": "user2"}, 4),
                                         (EXPECTED, {"organizationId": "blocked"}, 4),
                                         (EXPECTED, {"userBlockedReason": "blocked"}, 4),
                                         (("other", *EXPECTED[1:]), {}, 2)):
            read, write = os.pipe()
            vals = [dict(protocolVersion=1), AUTH, *([plan()] if expected else []), dict(AUTH, **changes)]
            with os.fdopen(read, "rb") as stream, os.fdopen(write, "wb") as writer:
                child = Child(writer.fileno(), vals)
                child.stdout = stream
                client = probe.Protocol(child, threading.Event(), lambda: True)
                if changes or count == 2:
                    with self.assertRaises(probe.LoginChanged):
                        client.read(expected)
                else:
                    value = client.read(expected)
                    self.assertEqual(probe.subject(value["observation"]), EXPECTED)
                    self.assertEqual("native_quota" in value, expected is not None)
                methods = ["initialize", "_x.ai/auth/info"]
                if expected:
                    methods.append("_x.ai/billing")
                methods.append("_x.ai/auth/info")
                self.assertEqual(child.sent, methods[:count])

    def test_wrong_id_duplicate_ambiguous_and_cancelled(self):
        for msg in ('{"id":true,"result":{}}', '{"id":2,"result":{}}',
                    '{"id":1,"result":{},"error":{}}', '{"id":1,"id":1,"result":{}}',
                    '{"id":1,"result":{"protocolVersion":true}}'):
            child = Mock()
            client = probe.Protocol(child, threading.Event(), lambda: True)
            client.buffer = b'{"jsonrpc":"2.0",' + msg[1:].encode() + b'\n'
            with self.assertRaises(ValueError):
                client.read(None)
            client.cancel.set()
            with self.assertRaises(InterruptedError):
                client.read(None)
            self.assertEqual(child.stdin.write.call_count, 1)

    def test_disk_switch_even_if_original_name_restored(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root).resolve()
            (home / "config.toml").touch()
            auth = home / "auth.json"
            auth.touch(mode=0o600)
            start = probe.files(home)
            self.assertTrue(start)
            other = home / "elsewhere"
            auth.rename(other)
            auth.touch(mode=0o600)
            self.assertNotEqual(start, probe.files(home))
            other.replace(auth)
            self.assertNotEqual(start, probe.files(home))
            (home / "auth-xai-subscription-token.json").symlink_to(auth)
            self.assertIsNone(probe.files(home))

    def test_failure_and_switch_precedence(self):
        route = Mock()
        cancel = threading.Event()
        value = {"observation": dict(source="Grok 登录记录", observed_at=datetime.now(timezone.utc).isoformat(),
                                     account_id=EXPECTED[0], workspace=EXPECTED[1], email=EXPECTED[2])}
        with (patch.object(probe.grok_terminal, "supported", return_value=True),
              patch.object(probe, "_settings", return_value={}),
              patch.object(probe, "_command", return_value=["grok"]),
              patch.object(probe, "_environment", return_value={probe.network_policy.INTERNAL: "local"}),
              patch.object(probe, "files", return_value="unchanged")):
            for code, targets, accepted in [(0, [probe.CHAT], True), (0, [], False), (1, [probe.CHAT], False),
                                            (0, ["https://other.invalid"], False)]:
                route.failure_observations.return_value = {"events": [{"target": t, "result": "connected"}
                                                                        for t in targets]}
                with patch.object(probe, "_run", return_value=(code, value)):
                    result = probe.query(None, Path("/home"), route, cancel, Mock())
                self.assertEqual(result["status"], "completed" if accepted else "failed")
                self.assertEqual("observation" in result, accepted)
                self.assertNotIn("identity", result)
            with patch.object(probe, "_run", side_effect=probe.LoginChanged):
                self.assertTrue(probe.query(None, Path("/home"), route, cancel, Mock())["revoke"])
