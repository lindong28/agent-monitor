"""Synthetic snapshots only. Optional wheels also exercise the real SDK serialization."""

import base64
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from agent_monitor.accounts import account_backup_job as job, account_cos, account_sources, account_vault as vault
from agent_monitor.accounts.account_metadata import BackupError, snapshot
from agent_monitor.runtime import account_backup

BUCKET = "agent-monitor-accounts-1234abcd-1234567890"
PASSWORD = base64.urlsafe_b64encode(bytes(range(32))).decode("ascii")
OTHER = base64.urlsafe_b64encode(bytes(reversed(range(32)))).decode("ascii")
START = datetime(2026, 1, 15, 16, 20, tzinfo=timezone.utc)


def source(name="self", hub=True):
    return dict(version=1, owner=name, codex=[
        dict(email="private@example.org", account_id="office", disabled=False, restricted=False)
    ] if hub else None, clients={"grok": None, "kimi": [], "agy": None})


class Remote:
    """Append-only until retention is explicitly enabled."""

    def __init__(self):
        self.data = {}
        self.bucket = BUCKET
        self.now = START
        self.interrupt = False
        self.writes = 0
        self.trusted = True

    def check(self):
        if not self.trusted:
            raise BackupError("private")

    def reserve(self):
        return self.bucket

    def locate(self):
        return self.bucket

    def confirm_absent(self):
        self.check()

    def create(self):
        self.check()

    def files(self):
        return list(self.data)

    def time(self):
        return self.now

    def create_file(self, name, blob):
        self.writes += 1
        if name in self.data:
            raise AssertionError("overwrite")
        self.data[name] = blob
        if self.interrupt:
            raise TimeoutError()

    def read(self, name, *, allow_missing=False):
        if allow_missing:
            return self.data.get(name)
        return self.data[name]

    def remove(self, name):
        del self.data[name]


class SourceTests(unittest.TestCase):
    def test_hub_client_uses_the_configured_hub_and_excludes_itself(self):
        here = "station", "desk", {"station": "private-client", "desk": "hub-alias", "lab": "lab"}
        with mock.patch.object(account_sources, "_topology", return_value=here), \
                mock.patch.object(account_sources, "local_source", return_value=source("station", False)), \
                mock.patch.object(account_sources, "_remote", return_value=[source("desk"), source("lab", False)]) as call:
            rows = account_sources.collect()["sources"]
            self.assertEqual([row["owner"] for row in rows], ["desk", "lab", "station"])
            call.assert_called_once_with("hub-alias", "_peers", "desk", "station")
            for bad in ([source("desk")], [source("lab"), source("desk", False)],
                        [source("desk"), source("station", False)]):
                call.return_value = bad
                with self.assertRaises(BackupError):
                    account_sources.collect()

    def test_hub_verifies_destination_and_propagates_no_cloud_secret(self):
        hub = "desk", "desk", {"desk": "local", "secondary": "another"}
        with mock.patch.object(account_sources, "_topology", return_value=hub), \
                mock.patch.object(account_sources, "local_source", return_value=source("desk")), \
                mock.patch.dict("os.environ", {vault.KEY: PASSWORD, vault.CLOUD[0]: "cloud"}), \
                mock.patch.object(subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, json.dumps([source("secondary", False)]).encode())
            self.assertEqual(len(account_sources.collect()["sources"]), 2)
            self.assertNotIn(vault.KEY, run.call_args.kwargs["env"])
            self.assertNotIn(vault.CLOUD[0], run.call_args.kwargs["env"])
            self.assertIn("StrictHostKeyChecking=yes", run.call_args.args[0])
            self.assertIn('account-backup _source secondary', run.call_args.args[0][-1])
            run.return_value.stdout = json.dumps([source("another", False)]).encode()
            with self.assertRaises(BackupError):
                account_sources.collect()
            run.return_value.stdout = b""
            with self.assertRaises(BackupError):
                account_sources.collect()
        with self.assertRaises(BackupError):
            account_sources._remote("-proxy", "_source", "secondary")

    def test_automatic_entry_is_opt_in_and_does_not_propagate_credentials(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(subprocess, "run") as run:
            root = Path(temp)
            cfg = job.path(root)
            account_backup.after_collection(root)
            run.assert_not_called()
            cfg.parent.mkdir(parents=True)
            for daily in (False, True):
                job._commit(cfg, dict(version=1, ready=True, daily=daily, rotate=False, bucket=BUCKET))
                run.return_value.returncode = 0
                with mock.patch.dict("os.environ", {vault.KEY: PASSWORD}):
                    account_backup.after_collection(root)
                self.assertEqual(run.call_count, int(daily))
            self.assertNotIn(vault.KEY, run.call_args.kwargs["env"])
            run.side_effect = subprocess.TimeoutExpired("test", 1)
            with mock.patch("sys.stderr", new_callable=io.StringIO) as out:
                account_backup.after_collection(root)
                self.assertIn("account-backup status", out.getvalue())
                self.assertNotIn(PASSWORD, out.getvalue())


@unittest.skipUnless(importlib.util.find_spec("cryptography"), "install requirements-account-backup.txt")
class VaultTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.file = self.root / "private"
        self.file.write_text(f"{vault.KEY}={PASSWORD}\n{vault.CLOUD[0]}=test\n{vault.CLOUD[1]}=sample\nX=$(exit 1)\n")
        self.file.chmod(0o600)
        self.remote = Remote()

        @contextmanager
        def connect(credentials):
            yield self.remote

        self.worker = job.Job(self.root)
        for patch in (mock.patch.object(job, "open_cos", connect),
                      mock.patch.object(job, "now", side_effect=lambda: self.remote.now),
                      mock.patch.object(account_sources, "_topology", return_value=("self", "self", {"self": None})),
                      mock.patch.object(account_sources, "collect", side_effect=self.capture)):
            patch.start()
            self.addCleanup(patch.stop)
        self.worker.run("configure", secrets_file=self.file)

    def capture(self):
        return snapshot([source()], self.remote.now)

    def test_sealed_bytes_only_and_offline_read_without_old_environment(self):
        self.worker.run("save")
        name, = self.remote.files()
        blob = self.remote.data[name]
        self.assertNotIn(b"private@example.org", blob)
        self.assertNotIn(PASSWORD.encode(), blob)
        self.assertNotIn(PASSWORD, self.worker.path.read_text())
        saved = self.root / name
        saved.write_bytes(blob)
        with mock.patch.object(job, "open_cos", side_effect=AssertionError), mock.patch.dict("os.environ", {}, clear=True):
            self.assertEqual(vault.read_copy(saved, PASSWORD), self.capture())
        for bad, key, filename in ((blob, OTHER, name), (blob[:-1], PASSWORD, name),
                                   (blob + b"!", PASSWORD, name), (blob, PASSWORD, vault.batch_name(START))):
            with self.assertRaises(BackupError):
                vault.unseal(bad, key, filename)
        with self.assertRaises(BackupError):
            vault.unseal(blob, PASSWORD, name, bucket=BUCKET.replace("1234", "1235"))
        bad = self.capture()
        bad["sources"][0]["codex"][0]["private"] = "no"
        with self.assertRaises(BackupError):
            vault.seal(bad, PASSWORD, BUCKET, name)
        self.file.chmod(0o644)
        with self.assertRaises(BackupError):
            vault.secrets(self.file)

    def test_new_machine_can_list_and_download_without_old_settings_or_recovery_key(self):
        from agent_monitor.cli import account_backup as cli
        self.worker.run("save")
        name, = self.remote.data
        cloud = self.root / "only-cloud"
        cloud.write_text(f"{vault.CLOUD[0]}=test\n{vault.CLOUD[1]}=sample\n")
        cloud.chmod(0o600)
        offline = self.root / "only-password"
        offline.write_text(f"{vault.KEY}={PASSWORD}\n")
        offline.chmod(0o600)

        @contextmanager
        def access(credentials):
            self.assertNotIn(vault.KEY, credentials)
            yield self.remote

        self.worker.path.unlink()
        original = cli.os.umask(0o077)
        self.addCleanup(cli.os.umask, original)
        with mock.patch.object(cli, "open_cos", access), mock.patch.object(job, "read", side_effect=AssertionError), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            args = ["--secrets-file", str(cloud)]
            self.assertEqual(cli.main(["list", *args]), 0)
            self.assertIn(name, out.getvalue())
            self.assertNotIn("private@example.org", out.getvalue())
            get = ["download", name, "--directory", str(self.root), *args]
            self.assertEqual(cli.main(get), 0)
            with mock.patch.object(vault, "secrets", side_effect=AssertionError) as reading:
                self.assertEqual(cli.main(get), 1)
                self.assertIn("同名文件", err.getvalue())
                self.assertEqual(cli.main(["download", name, "--directory", str(self.root / "absent"), *args]), 1)
                self.assertIn("现有目录", err.getvalue())
                reading.assert_not_called()
            target = self.root / name
            self.assertEqual(target.read_bytes(), self.remote.data[name])
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            self.assertEqual(cli.main(["inspect", str(target), "--secrets-file", str(offline)]), 0)
            self.assertIn("private@example.org", out.getvalue())
            self.assertNotIn(PASSWORD, out.getvalue() + err.getvalue())
            self.assertEqual(self.remote.writes, 1)

    def test_replace_writer_reattaches_only_to_latest_verified_batch_without_automatic_actions(self):
        self.worker.run("save")
        first, = self.remote.files()
        self.remote.now += timedelta(days=1)
        self.worker.run("save")
        latest = job.read(self.worker.path)["last"]
        new = job.Job(self.root / "other")
        def attach(name):
            new.run("attach", secrets_file=self.file, latest=name)
        with self.assertRaises(BackupError):
            attach(first)
        with mock.patch.object(account_sources, "_topology", return_value=("other", "other", {"other": None})):
            with self.assertRaises(BackupError):
                attach(latest)
        with mock.patch.object(self.remote, "read", return_value=b"broken"), self.assertRaises(BackupError):
            attach(latest)
        self.assertFalse(new.path.exists())
        attach(latest)
        self.assertEqual(self.remote.writes, 2)
        status = job.read(new.path)
        self.assertEqual(status["last"], latest)
        self.assertFalse(status["daily"] or status["rotate"] or status["pending"])
        new.run("verify")
        self.remote.now += timedelta(days=1)
        new.run("tick")
        self.assertEqual(self.remote.writes, 2)
        new.run("save")
        self.assertEqual(self.remote.writes, 3)
        # An outdated installation must never silently resume a superseded series.
        self.remote.now += timedelta(days=1)
        with self.assertRaises(BackupError):
            self.worker.run("save")
        self.assertEqual(self.remote.writes, 3)

    def test_reserved_creation_requires_explicit_resume_at_same_destination(self):
        self.worker.path.unlink()
        with mock.patch.object(self.remote, "create", side_effect=TimeoutError), self.assertRaises(TimeoutError):
            self.worker.run("configure", secrets_file=self.file)
        self.assertFalse(job.read(self.worker.path)["ready"])
        with mock.patch.object(self.remote, "check", side_effect=BackupError("absent")), self.assertRaises(BackupError):
            self.worker.run("verify")
        with mock.patch.object(self.remote, "create", wraps=self.remote.create) as attempt:
            with self.assertRaises(BackupError):
                self.worker.run("configure", secrets_file=self.file)
            with self.assertRaises(BackupError):
                self.worker.run("resume-setup", reserved=BUCKET.replace("1234", "abcd"))
            attempt.assert_not_called()
            with mock.patch.object(self.remote, "confirm_absent", side_effect=BackupError("unknown")):
                with self.assertRaises(BackupError):
                    self.worker.run("resume-setup", reserved=BUCKET)
            attempt.assert_not_called()
            self.worker.run("resume-setup", reserved=BUCKET)
            attempt.assert_called_once_with()
            with self.assertRaises(BackupError):
                self.worker.run("resume-setup", reserved=BUCKET)
            attempt.assert_called_once_with()
        self.assertTrue(job.read(self.worker.path)["ready"])
        self.assertEqual(self.remote.writes, 0)

    def test_timeout_and_read_only_reconciliation_never_replay(self):
        self.remote.interrupt = True
        with self.assertRaises(TimeoutError):
            self.worker.run("save")
        self.assertIsNone(job.read(self.worker.path)["last"])
        self.assertIn("verify", job.describe(self.root))
        with self.assertRaises(BackupError):
            self.worker.run("save")
        self.remote.interrupt = False
        self.worker.run("verify")
        self.assertEqual(self.remote.writes, 1)
        self.assertEqual(job.read(self.worker.path)["last"], self.remote.files()[0])

    def test_explicit_verify_releases_only_a_confirmed_absent_upload(self):
        self.worker.run("save")
        last = job.read(self.worker.path)["last"]
        self.worker.run("enable", rotate=True)
        self.remote.now += timedelta(days=1)
        self.remote.interrupt = True
        with self.assertRaises(TimeoutError):
            self.worker.run("tick")
        key = job.read(self.worker.path)["pending"]["name"]
        del self.remote.data[key]  # No object was committed at the lost PUT.
        self.remote.now += timedelta(hours=2)
        with self.assertRaises(BackupError):
            self.worker.run("tick")
        with mock.patch.object(self.remote, "files", return_value=[key, last]):
            with self.assertRaises(BackupError):
                self.worker.run("verify")
        self.assertEqual(job.read(self.worker.path)["pending"]["name"], key)
        with self.assertRaisesRegex(BackupError, "未找到"):
            self.worker.run("verify")
        rec = job.read(self.worker.path)
        self.assertIsNone(rec["pending"])
        self.assertEqual(rec["last"], last)
        self.assertTrue(rec["failed"])
        self.assertIn("未找到", job.describe(self.root))
        self.assertEqual(self.remote.writes, 2)
        self.remote.interrupt = False
        self.worker.run("save")
        self.assertEqual(self.remote.writes, 3)
        self.assertEqual(len(self.remote.data), 2)

    def test_daily_retirement_needs_a_complete_readable_replacement(self):
        self.worker.run("save")
        first, = self.remote.files()
        self.worker.run("enable", rotate=True)
        self.worker.run("tick")
        self.assertEqual(self.remote.writes, 1)
        self.remote.now += timedelta(days=29)
        self.worker.run("tick")
        self.assertEqual(len(self.remote.files()), 2)
        self.remote.now += timedelta(days=2)
        self.remote.trusted = False
        with self.assertRaises(BackupError):
            self.worker.run("tick")
        self.assertIn(first, self.remote.files())
        self.remote.trusted = True
        self.worker.run("tick")
        self.assertEqual(self.remote.writes, 2)
        self.remote.now += timedelta(hours=2)
        self.worker.run("tick")
        self.assertEqual(self.remote.writes, 3)
        self.assertNotIn(first, self.remote.files())
        self.assertEqual(len(self.remote.files()), 2)
        self.worker.run("off")
        self.remote.now += timedelta(days=50)
        self.worker.run("tick")
        self.assertEqual(len(self.remote.files()), 2)
        self.assertEqual(self.remote.writes, 3)

    def test_unverified_current_or_older_copy_stops_rotation(self):
        self.worker.run("save")
        first, = self.remote.files()
        self.remote.now += timedelta(days=1)
        self.worker.run("save")
        self.worker.run("enable", rotate=True)
        self.remote.data[first] = b"damaged"
        self.remote.now += timedelta(days=35)
        with self.assertRaises(BackupError):
            self.worker.run("tick")
        self.assertEqual(len(self.remote.files()), 3)
        last = job.read(self.worker.path)["last"]
        self.assertEqual(vault.verify_copy(self.remote, last, PASSWORD), self.capture())
        self.remote.now += timedelta(days=1)
        self.file.write_text(self.file.read_text().replace(PASSWORD, OTHER))
        with self.assertRaises(BackupError):
            self.worker.run("save")
        self.assertEqual(len(self.remote.files()), 3)


class CostAndPrivacyTests(unittest.TestCase):
    def test_reject_nonprivate_policy_versioning_region_and_wrong_key(self):
        client = mock.Mock()
        target = account_cos.COS(client, RuntimeError)
        target.bucket = BUCKET
        client.list_buckets.return_value = {"Buckets": {"Bucket": [{"Name": BUCKET, "Location": "ap-shanghai"}]}}
        client.get_bucket_acl.return_value = {"Owner": {"ID": "A"}, "AccessControlList": {"Grant": [
            {"Grantee": {"ID": "A"}, "Permission": "FULL_CONTROL"}]}}
        client.get_bucket_policy.return_value = client.get_bucket_lifecycle.return_value = None
        client.get_bucket_versioning.return_value = {}
        target.check()
        for call, data in [(client.get_bucket_policy, {"allow": True}), (client.get_bucket_versioning, {"Status": "Enabled"}),
                           (client.get_bucket_lifecycle, {"rules": []}), (client.get_bucket_acl, {"Owner": {"ID": "A"},
                            "AccessControlList": {"Grant": [{"Grantee": {"URI": "*"}}]}}),
                           (client.list_buckets, {"Buckets": {"Bucket": [{"Name": BUCKET, "Location": "elsewhere"}]}})]:
            with mock.patch.object(call, "return_value", data), self.assertRaises(BackupError):
                target.check()
        for name in ("other", "../accounts", "accounts-v1-unknown"):
            with self.assertRaises(BackupError):
                target.remove(name)
        client.delete_object.assert_not_called()


@unittest.skipUnless(importlib.util.find_spec("qcloud_cos"), "install requirements-account-backup.txt")
class SerializationTests(unittest.TestCase):
    def test_sdk_no_redirect_no_retry_fresh_private_bucket_and_round_trip(self):
        from urllib.parse import urlsplit
        import requests
        from requests.adapters import BaseAdapter

        class Local(BaseAdapter):
            def __init__(self):
                self.calls = []
                self.remaining = 0
                self.stored = {}
                self.created = False
                self.redirect = False
                self.override = None

            def send(adapter, request, **kwargs):
                uri = urlsplit(request.url)
                adapter.calls.append((request.method, uri.hostname, uri.path))
                self.assertTrue(kwargs["verify"])
                self.assertEqual(kwargs["proxies"]["https"], "http://127.0.0.1:9")
                self.assertEqual(uri.scheme, "https")
                body = "<OK/>"
                status = 200
                if uri.hostname == "service.cos.myqcloud.com":
                    rows = "<Bucket><Name>other-1234567890</Name><Location>ap-shanghai</Location></Bucket>"
                    if adapter.created:
                        rows += f"<Bucket><Name>{BUCKET}</Name><Location>ap-shanghai</Location></Bucket>"
                    body = f"<ListAllMyBucketsResult><Buckets>{rows}</Buckets></ListAllMyBucketsResult>"
                else:
                    self.assertEqual(uri.hostname, BUCKET + ".cos.ap-shanghai.myqcloud.com")
                    if request.method == "PUT":
                        self.assertEqual(request.headers["x-cos-acl"], b"private")
                        if uri.path == "/":
                            self.assertFalse(adapter.created)
                            adapter.created = True
                        else:
                            self.assertEqual(request.headers["x-cos-forbid-overwrite"], b"true")
                            self.assertNotIn(uri.path, adapter.stored)
                            adapter.stored[uri.path] = request.body
                    elif request.method == "DELETE":
                        del adapter.stored[uri.path]
                        status = 204
                    elif uri.path != "/":
                        if uri.path not in adapter.stored:
                            status = 404
                            body = "<Error><Code>NoSuchKey</Code><Message>Missing</Message><Resource>/key</Resource><RequestId>fixture</RequestId></Error>"
                        else:
                            body = adapter.stored[uri.path]
                    elif "acl" in uri.query:
                        body = ("<AccessControlPolicy><Owner><ID>A</ID></Owner>"
                                "<AccessControlList><Grant><Grantee><ID>A</ID></Grantee>"
                                "<Permission>FULL_CONTROL</Permission></Grant></AccessControlList></AccessControlPolicy>")
                    elif "versioning" in uri.query:
                        body = "<VersioningConfiguration/>"
                    elif "policy" in uri.query or "lifecycle" in uri.query:
                        status = 404
                        code = "NoSuchBucketPolicy" if "policy" in uri.query else "NoSuchLifecycleConfiguration"
                        body = f"<Error><Code>{code}</Code><Message>absent</Message><Resource>/</Resource><RequestId>fixture</RequestId></Error>"
                    else:
                        rows = "".join(f"<Contents><Key>{path[1:]}</Key></Contents>" for path in adapter.stored)
                        body = f"<ListBucketResult><IsTruncated>false</IsTruncated>{rows}</ListBucketResult>"
                response = requests.Response()
                response.request, response.url = request, request.url
                response.status_code = status
                response.headers["Date"] = "Thu, 15 Jan 2026 16:20:00 GMT"
                if adapter.override and adapter.override[0] in uri.query:
                    _, response.status_code, headers, body = adapter.override
                    response.headers.update(headers)
                if adapter.redirect:
                    response.status_code = 302
                    response.headers["Location"] = "https://not-allowed.invalid/"
                response.raw = io.BytesIO(body if isinstance(body, bytes) else body.encode())
                return response

            def close(self):
                pass

        transport = Local()
        session = requests.Session()
        session.trust_env = False
        session.proxies["https"] = "http://127.0.0.1:9"
        session.mount("https://", transport)
        creds = dict(zip(vault.CLOUD, ("test-identifier", "test-key", None)))
        with mock.patch.object(account_cos.network_policy, "session", return_value=session), \
                mock.patch.object(account_cos.network_policy, "close"), \
                mock.patch.object(account_cos.secrets, "token_hex", return_value="1234abcd"), \
                account_cos.open_cos(creds) as store:
            store.bucket = store.reserve()
            self.assertEqual(store.bucket, BUCKET)
            with self.assertRaises(BackupError):
                store.locate()
            store.create()
            self.assertEqual(store.locate(), BUCKET)
            store.check()
            self.assertEqual(store.time(), START)
            # Shanghai COS may reply to GET /?policy with an empty 404.
            headers = {"server": "tencent-cos", "content-length": "0", "x-cos-request-id": "fixture"}
            transport.override = ("policy", 404, headers, b"")
            store.check()
            for reply in [
                ("policy", 403, headers, b""), ("policy", 404, {}, b""),
                ("policy", 404, {**headers, "server": "proxy"}, b""),
                ("policy", 404, {**headers, "x-cos-request-id": ""}, b""),
                ("policy", 404, {**headers, "x-cos-error-code": "NoSuchBucket"}, b""),
                ("policy", 404, {**headers, "content-length": "13"}, b""),
                ("policy", 404, headers, b"Invalid error"),
                ("policy", 200, {}, b'{"Statement":[]}'),
                ("acl", 404, headers, b""), ("lifecycle", 404, headers, b""),
            ]:
                transport.override = reply
                with self.subTest(reply=reply), self.assertRaises(BackupError):
                    store.check()
            transport.override = None
            self.assertEqual(store.files(), [])
            filename = vault.batch_name(START)
            store.create_file(filename, b"synthetic")
            self.assertEqual(store.read(filename), b"synthetic")
            self.assertEqual(store.files(), [filename])
            store.remove(filename)
            self.assertFalse(transport.stored)
            self.assertIsNone(store.read(filename, allow_missing=True))
            with self.assertRaises(BackupError):
                store.read(filename)
            transport.redirect = True
            count = len(transport.calls)
            with self.assertRaises(BackupError):
                store.check()
            self.assertEqual(len(transport.calls), count + 1)
