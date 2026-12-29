"""Optional Shanghai COS adapter, scoped to one private account-directory bucket."""

from collections.abc import Mapping
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
import logging
import os
import re
import secrets
from urllib.parse import urlsplit

from agent_monitor.accounts.account_metadata import BackupError, require
from agent_monitor.accounts.account_vault import BATCH, BUCKET, CLOUD, KEY, LIMIT
from agent_monitor.network import network_policy

REGION = "ap-shanghai"
PRIVATE = "未能确认专用桶的归属、上海地域或私有权限。请核对 COS 配置，未轮换。"
ERROR = "无法核实 COS 请求结果。请检查网络、私有桶和授权，先读取当前状态再继续。"


def _empty_policy_error(exc):
    # COS treats GET /?policy 404 as Policy Not Found. For an empty body
    # cos-python-sdk-v5 1.8.3 passes response headers instead of error XML.
    headers = exc.get_origin_msg()
    return (exc.get_error_code() == "Unknown" and isinstance(headers, Mapping)
            and headers.get("Server") == "tencent-cos" and headers.get("Content-Length") == "0"
            and headers.get("Date") and headers.get("x-cos-request-id")
            and not any(k.lower().startswith("x-cos-error") for k in headers))


@contextmanager
def open_cos(credentials):
    """Only invoked inside the dedicated backup CLI process."""
    for key in (*CLOUD, KEY, "COS_SECRET_ID", "COS_SECRET_KEY", "COS_SESSION_TOKEN"):
        os.environ.pop(key, None)
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        try:
            from qcloud_cos import CosConfig, CosS3Client
            from qcloud_cos.cos_exception import CosServiceError
        except ImportError:
            raise BackupError("请先安装账号清单的 COS 可选依赖，详见 account-backup --help。") from None
        with network_policy.session() as session:
            require(session.verify and not session.trust_env and session.proxies.get("https"), ERROR)
            config = CosConfig(Region=REGION, SecretId=credentials[CLOUD[0]], SecretKey=credentials[CLOUD[1]],
                               Token=credentials.get(CLOUD[2]) or None, Scheme="https", Timeout=12,
                               Proxies=session.proxies.copy())
            client = CosS3Client(config, retry=0, session=session)
            target = COS(client, CosServiceError)
            send = session.send

            def scoped(request, **kw):
                u = urlsplit(request.url)
                expected = target.endpoint
                require(expected and expected[:3] == (request.method, u.netloc, u.path or "/") and u.scheme == "https"
                        and kw.get("verify") and kw.get("proxies", {}).get("https") == session.proxies["https"], ERROR)
                if expected[3] == "get_bucket_policy":
                    require(u.query in ("policy", "policy=") and request.headers.get("Authorization"), ERROR)
                target.endpoint = None
                kw["allow_redirects"] = False
                result = send(request, **kw)
                if 300 <= result.status_code < 400:
                    result.close()
                    raise BackupError(ERROR)
                if result.headers.get("Date"):
                    target.clock = parsedate_to_datetime(result.headers["Date"])
                return result

            session.send = scoped
            yield target
    finally:
        network_policy.close()
        logging.disable(previous)


class COS:
    def __init__(self, client, service_error):
        self.client = client
        self.service_error = service_error
        self.bucket = None
        self.clock = self.endpoint = None

    def _call(self, action, *, key=None, missing=None, **options):
        listing = action == "list_buckets"
        host = "service.cos.myqcloud.com" if listing else f"{self.bucket}.cos.{REGION}.myqcloud.com"
        if not listing:
            require(isinstance(self.bucket, str) and re.fullmatch(BUCKET, self.bucket), PRIVATE)
            options["Bucket"] = self.bucket
        if key is not None:
            require(re.fullmatch(BATCH, key), ERROR)
            options["Key"] = key
        method = {"create_bucket": "PUT", "put_object": "PUT", "delete_object": "DELETE"}.get(action, "GET")
        self.endpoint = (method, host, "/" + (key or ""), action)
        try:
            return getattr(self.client, action)(**options)
        except self.service_error as exc:
            if missing and exc.get_status_code() == 404:
                if exc.get_error_code() in missing or (action == "get_bucket_policy" and _empty_policy_error(exc)):
                    return None
            raise BackupError(ERROR) from None
        except Exception:
            raise BackupError(ERROR) from None
        finally:
            self.endpoint = None

    def _list(self):
        root = self._call("list_buckets")
        rows = (root.get("Buckets") or {}).get("Bucket") or []
        require(isinstance(rows, list) and len(rows) == len({r["Name"] for r in rows}), PRIVATE)
        return {r["Name"]: r["Location"] for r in rows}

    def reserve(self):
        buckets = self._list()
        ids = {name.rsplit("-", 1)[-1] for name in buckets}
        require(len(ids) == 1 and not any(re.fullmatch(BUCKET, name) for name in buckets),
                "未能确认唯一归属，或已有专用桶。请核对原配置，没有新建第二个桶。")
        name = "agent-monitor-accounts-" + secrets.token_hex(4) + "-" + ids.pop()
        require(re.fullmatch(BUCKET, name), PRIVATE)
        return name

    def locate(self):
        matches = [name for name, region in self._list().items()
                   if region == REGION and re.fullmatch(BUCKET, name)]
        require(len(matches) == 1, "请在本人 COS 核实上海专用桶。未找到唯一匹配，未改动云端。")
        return matches[0]

    def confirm_absent(self):
        require(self.bucket not in self._list(), "同名桶已存在，请运行 account-backup verify。")
        require(self._call("get_bucket_acl", missing={"NoSuchBucket"}) is None, PRIVATE)

    def create(self):
        buckets = self._list()
        require({name.rsplit("-", 1)[-1] for name in buckets} == {self.bucket.rsplit("-", 1)[-1]}
                and not any(re.fullmatch(BUCKET, name) for name in buckets),
                "账号归属变化或专用桶已存在，请先核对原配置。")
        self._call("create_bucket", ACL="private")

    def check(self):
        require(self._list().get(self.bucket) == REGION, PRIVATE)
        acl = self._call("get_bucket_acl")
        owner = acl.get("Owner", {}).get("ID")
        grants = acl.get("AccessControlList", {}).get("Grant", [])
        require(owner and grants and all(grant.get("Grantee", {}).get("ID") == owner
                and not grant["Grantee"].get("URI") for grant in grants), PRIVATE)
        require(self._call("get_bucket_policy", missing={"NoSuchBucketPolicy"}) is None, PRIVATE)
        require(self._call("get_bucket_lifecycle", missing={"NoSuchLifecycleConfiguration"}) is None, PRIVATE)
        version = self._call("get_bucket_versioning")
        require(isinstance(version, dict) and not version.get("Status"), PRIVATE)

    def time(self):
        require(self.clock and self.clock.tzinfo, ERROR)
        return self.clock

    def files(self):
        result = self._call("list_objects", Prefix="accounts-v1-")
        require(str(result["IsTruncated"]).lower() == "false", "清单目录过大，未更改已有批次。")
        return sorted(row["Key"] for row in result.get("Contents", []) if re.fullmatch(BATCH, row["Key"]))

    def create_file(self, name, blob):
        self._call("put_object", key=name, Body=blob, ACL="private", ContentType="application/octet-stream",
                   Metadata={"x-cos-forbid-overwrite": "true"})

    def read(self, name, *, allow_missing=False):
        result = self._call("get_object", key=name, missing={"NoSuchKey"} if allow_missing else None)
        if result is None and allow_missing:
            return None
        stream = result["Body"].get_raw_stream()
        try:
            data = stream.read(LIMIT + 1)
            require(0 < len(data) <= LIMIT, ERROR)
            return data
        finally:
            stream.close()

    def remove(self, name):
        self._call("delete_object", key=name)
        require(name not in self.files(), "未能核对旧批次轮换结果，请在 COS 核对该批次。")
