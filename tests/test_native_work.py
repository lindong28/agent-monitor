"""Evidence for current accounts. No real client, login, work or upstream calls."""
from dataclasses import replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from agent_monitor import client_registry as registry, hub_config
from agent_monitor.accounts import agy_native, agy_terminal, grok_observe, grok_metrics, native_work
from agent_monitor.accounts.client_store import Store
from tests.test_agy_terminal import payload
from tests.test_grok_terminal import packet


class WorkTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.root = self.home / "state"
        self.project = self.home / "project"
        self.project.mkdir()
        self.sid = str(uuid.uuid4())
        self.mail = "dev@example.org"
        self.at = datetime.now(timezone.utc)
        for ctx in (patch.dict(os.environ, {"HOME": str(self.home)}, clear=True),
                    patch.object(hub_config, "local_machine", return_value="worker"),
                    patch.object(registry, "root_path", return_value=self.root)):
            ctx.start()
            self.addCleanup(ctx.stop)

    def prepare(self, agent):
        store = Store(self.root, registry.CLIENTS[agent], "worker")
        state = store.read()
        person = state["profiles"]["native"]
        self.assertIsNone(native_work.begin(store, state))
        person["name"] = "Local"
        if agent == "agy":
            person["quota"] = dict(agy_terminal.parse(payload(self.mail), self.at), source=agy_native.SOURCE)
            person["native_epoch"] = agy_native.epoch(store)
            guard = patch.object(agy_native, "current", return_value=True)
        else:
            ident = dict(source=grok_metrics.LOGIN, observed_at=self.at.isoformat(),
                         account_id="dev", workspace="team", email=self.mail)
            person["native_plan"] = dict(source=grok_observe.SOURCE, observed_identity=ident,
                                        observed_at=ident["observed_at"],
                                        windows=[dict(label=next(iter(grok_observe.PERIODS.values())),
                                                      unit="percent", remaining=18, reset_at="2099-01-01T00:00:00Z")])
            guard = patch.object(grok_observe, "current", return_value=True)
            stamp = patch.object(grok_observe, "epoch", return_value="one")
            stamp.start()
            self.addCleanup(stamp.stop)
        guard.start()
        self.addCleanup(guard.stop)
        with store.acquire():
            store.save(state)
        work = native_work.begin(store, state)
        self.assertIsNotNone(work)
        home = store.client.native_home()
        path = (home / "sessions" / "encoded" / self.sid / "usage.json" if agent == "grok"
                else home / "brain" / self.sid / ".system_generated/logs/transcript.jsonl")
        path.parent.mkdir(parents=True)
        path.write_bytes(b"fixture")
        # Exercise the projection on file systems without birth times too.
        start = work.started if hasattr(path.stat(), "st_birthtime") else -1
        return store, replace(work, started=start, project=self.project), path

    def test_exact_version_and_no_credential_or_context_copy(self):
        for agent in ("grok", "agy"):
            with self.subTest(agent=agent):
                store, work, path = self.prepare(agent)
                args = (agent, self.sid, path, str(self.project))
                self.assertIsNone(native_work.receipt(*args))
                self.assertFalse(native_work.complete(store, work, self.sid, ("other",)))
                self.assertFalse(native_work.complete(store, replace(work, epoch="other"), self.sid, work.subject))
                self.assertFalse(native_work.complete(store, replace(work, started=10**12), self.sid, work.subject))
                self.assertTrue(native_work.complete(store, work, self.sid, work.subject))
                self.assertFalse(native_work.complete(store, work, self.sid, work.subject))
                self.assertEqual(native_work.receipt(*args),
                                 {"name": "Local", "account_id": work.subject[0], "email": self.mail})
                self.assertIsNone(native_work.receipt(*args[:3], str(self.home)))
                with patch.object(hub_config, "local_machine", return_value="other"):
                    self.assertIsNone(native_work.receipt(*args))
                record, = list((store.folder / "work").iterdir())
                self.assertEqual(record.stat().st_mode & 0o777, 0o600)
                self.assertEqual(len(record.read_bytes()), 64)
                for value in (self.mail, str(self.project), self.sid, "fixture"):
                    self.assertNotIn(value, record.name + record.read_text())
                path.write_bytes(b"another")
                self.assertIsNone(native_work.receipt(*args))

    def test_exit_while_automatic_read_holds_control_lock(self):
        for agent in ("grok", "agy"):
            with self.subTest(agent=agent):
                store, launch, path = self.prepare(agent)
                with store.acquire():
                    state = store.read()
                    store.queue(state, "quota", [state["profiles"]["native"]], batch=False,
                                resume=None, connection=None, automatic=True)
                    self.assertFalse(native_work.complete(store, replace(launch, epoch="different"),
                                                          self.sid, launch.subject))
                    self.assertTrue(native_work.complete(store, launch, self.sid, launch.subject))
                for _ in range(2):
                    self.assertEqual(native_work.receipt(agent, self.sid, path, str(self.project))["account_id"],
                                     launch.subject[0])

    def test_contradictory_status_never_authenticates_work(self):
        store, launch, path = self.prepare("agy")
        for key, other in (("session_id", str(uuid.uuid4())), ("conversation_id", str(uuid.uuid4())),
                           ("transcript_path", str(path) + ".other"), ("transcript_path", [])):
            with self.subTest(key=key, other=other), tempfile.TemporaryDirectory() as folder:
                msg = dict(email=self.mail, session_id=self.sid, conversation_id=self.sid,
                           transcript_path=str(path))
                native_work.callback(folder, json.dumps(msg).encode())
                native_work.callback(folder, json.dumps({**msg, key: other}).encode())
                self.assertFalse(native_work.finish_agy(store, launch, folder))
        with tempfile.TemporaryDirectory() as folder:
            native_work.callback(folder, json.dumps(msg).encode())
            self.assertTrue(native_work.finish_agy(store, launch, folder))

    def test_agy_initial_empty_status_precedes_the_real_conversation(self):
        store, work, path = self.prepare("agy")
        empty = dict(email="", session_id="", conversation_id="",
                     transcript_path=str(self.home / agy_native._transcript("")))
        full = dict(email=self.mail, session_id=self.sid, conversation_id=self.sid,
                    transcript_path=str(path))
        for before in ({**empty, "transcript_path": str(path)}, {**empty, "session_id": self.sid},
                       {**empty, "email": "different@example.test"}, {**empty, "email": False}):
            with tempfile.TemporaryDirectory() as folder:
                for data in (before, full):
                    native_work.callback(folder, json.dumps(data).encode())
                self.assertFalse(native_work.finish_agy(store, work, folder))
        with tempfile.TemporaryDirectory() as folder:
            for data in (empty, {**empty, "email": self.mail}):
                native_work.callback(folder, json.dumps(data).encode())
            self.assertFalse(native_work.finish_agy(store, work, folder))
            native_work.callback(folder, json.dumps(full).encode())
            self.assertTrue(native_work.finish_agy(store, work, folder))

    def test_agy_same_session_and_person_only(self):
        store, work, path = self.prepare("agy")
        def emit(email, sid):
            native_work.callback(self.project, json.dumps({"session_id": sid, "email": email}).encode())
        emit(self.mail, "")
        self.assertFalse(native_work.finish_agy(store, work, self.project))
        emit(self.mail, self.sid)
        emit("other@example.org", self.sid)
        self.assertFalse(native_work.finish_agy(store, work, self.project))
        other = self.home / "launch"
        other.mkdir()
        native_work.callback(other, payload(self.mail, session_id=self.sid).encode())
        self.assertTrue(native_work.finish_agy(store, work, other))
        self.assertEqual(native_work.receipt("agy", self.sid, path, self.project)["email"], self.mail)

    def test_grok_startup_is_not_evidence_of_work(self):
        capture = grok_metrics.Observation(self.sid)
        point = self.sid, "dev", "team", self.mail
        self.assertTrue(capture.receive(packet(point)))
        self.assertFalse(capture.work)
        self.assertTrue(capture.receive(packet(point, kind="grok_code.turn.count")))
        self.assertTrue(capture.work)
        self.assertFalse(capture.receive(packet((self.sid,"dev","other", self.mail), kind="grok_code.turn.count")))
        self.assertIsNone(capture.result())
