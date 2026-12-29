"""Authenticated account snapshots. Reading a saved file needs no storage access."""

from datetime import datetime, timedelta, timezone
import hmac
import json
import os
from pathlib import Path
import re
import stat
import uuid

from agent_monitor.accounts.account_metadata import BackupError, require, validate_snapshot
from agent_monitor.accounts.account_sources import MAX_BYTES

KEY = "AGENT_MONITOR_ACCOUNT_BACKUP_KEY"
CLOUD = ("TENCENTCLOUD_SECRET_ID", "TENCENTCLOUD_SECRET_KEY", "TENCENTCLOUD_SESSION_TOKEN")
BUCKET = r"agent-monitor-accounts-[a-f0-9]{8}-[1-9][0-9]{4,15}"
BATCH = r"accounts-v1-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{32}\.fernet"
LIMIT = MAX_BYTES * 2
INVALID = "无法验证清单。请核对恢复密码、原文件名和下载内容。未修改账号。"
PRIVATE = "请核对本机私有配置的路径、所有者、权限及所需的变量。不要在命令行输入密码。"


def secrets(path, *, cloud=False, key=True):
    """Only parse exact variable assignments. No shell expansion or environment fallback."""
    needed = ({KEY} if key else set()) | (set(CLOUD) if cloud else set())
    result = {}
    try:
        with Path(path).expanduser().open("rb") as stream:
            st = os.fstat(stream.fileno())
            require(stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and not (st.st_mode & 0o077), PRIVATE)
            for line in stream:
                name, sep, value = line.strip().removeprefix(b"export ").partition(b"=")
                if not sep or name not in {item.encode("ascii") for item in needed}:
                    continue
                field = name.decode("ascii")
                require(field not in result, PRIVATE)
                if value[:1] in (b"'", b'"') and value[:1] == value[-1:]:
                    value = value[1:-1]
                require(not any(c < 33 or c > 126 for c in value), PRIVATE)
                result[field] = value.decode("ascii")
    except (OSError, ValueError):
        raise BackupError(PRIVATE) from None
    require(all(result.get(k) for k in needed if k != CLOUD[-1]), PRIVATE)
    return result


def _cipher(password):
    try:
        from cryptography.fernet import Fernet
    except ImportError:
        raise BackupError("请在本机安装账号清单的可选加密依赖，详见 account-backup --help。") from None
    require(isinstance(password, str) and re.fullmatch(r"[A-Za-z0-9_-]{43}=", password), INVALID)
    return Fernet(password.encode("ascii"))


def batch_name(now):
    return "accounts-v1-" + now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex + ".fernet"


def timestamp(name):
    require(isinstance(name, str) and re.fullmatch(BATCH, name), INVALID)
    return datetime.strptime(name.split("-")[2], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)


def seal(snapshot, password, bucket, name):
    require(re.fullmatch(BUCKET, bucket), INVALID)
    data = validate_snapshot(snapshot)
    require(datetime.fromisoformat(data["captured_at"]).replace(microsecond=0) == timestamp(name), INVALID)
    raw = json.dumps({"version": 1, "bucket": bucket, "file": name, "snapshot": data},
                     ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    require(len(raw) <= MAX_BYTES, "账号清单过大，未上传。")
    return _cipher(password).encrypt(raw)


def unseal(blob, password, name, *, bucket=None):
    require(isinstance(blob, bytes) and 0 < len(blob) <= LIMIT, INVALID)
    cipher = _cipher(password)
    try:
        import base64
        # Reject appended or truncated encodings, even when the underlying token decodes.
        require(base64.urlsafe_b64encode(base64.urlsafe_b64decode(blob)) == blob, INVALID)
        value = json.loads(cipher.decrypt(blob))
        require(set(value) == {"version", "bucket", "file", "snapshot"}, INVALID)
        require(type(value["version"]) is int and value["version"] == 1 and value["file"] == name, INVALID)
        require(re.fullmatch(BUCKET, value["bucket"]) and bucket in (None, value["bucket"]), INVALID)
        data = validate_snapshot(value["snapshot"])
        require(datetime.fromisoformat(data["captured_at"]).replace(microsecond=0) == timestamp(name), INVALID)
        return data
    except Exception:
        raise BackupError(INVALID) from None


def read_copy(path, password):
    source = Path(path)
    with source.open("rb") as handle:
        return unseal(handle.read(LIMIT + 1), password, source.name)


def verify_copy(store, name, password, *, expected=None):
    blob = store.read(name)
    if expected is not None:
        require(hmac.compare_digest(expected, blob), "远端内容与本次上传不一致。请检查原批次，未轮换。")
    return unseal(blob, password, name, bucket=store.bucket)


def members(snapshot):
    return sorted((source["owner"], source["codex"] is not None) for source in snapshot["sources"])


def publish(store, password, data, name, mark_pending, *, previous=None):
    """A lost response leaves the same key pending for a read-only reconciliation."""
    blob = seal(data, password, store.bucket, name)
    store.check()
    names = store.files()
    require(max(names, default=None) == previous and name not in names, "批次目录已变化，请核对最近一次保全。")
    mark_pending(name, blob)
    store.create_file(name, blob)
    result = verify_copy(store, name, password, expected=blob)
    require(result == data, INVALID)
    return result


def retire(store, password, newest, now):
    """Only run after verifying a new, complete, independently unlockable batch."""
    store.check()
    require(abs(now - store.time()) < timedelta(minutes=5), "本机和存储时间不一致，保留旧件。")
    files = store.files()
    require(newest in files and abs(now - timestamp(newest)) < timedelta(minutes=5), INVALID)
    current = verify_copy(store, newest, password)
    candidates = []
    for name in files:
        if name == newest or not re.fullmatch(BATCH, name):
            continue
        created = timestamp(name)
        require(created <= timestamp(newest), "存在更新批次或时钟异常，保留旧件。")
        if now - created >= timedelta(days=30):
            require(members(verify_copy(store, name, password)) == members(current),
                    "备份所属机变化，保留旧件。")
            candidates.append(name)
    removed = []
    for name in sorted(candidates):
        # Check the survivor and the individual candidate immediately before removal.
        require(verify_copy(store, newest, password) == current, INVALID)
        require(members(verify_copy(store, name, password)) == members(current), INVALID)
        store.remove(name)
        removed.append(name)
    return removed
