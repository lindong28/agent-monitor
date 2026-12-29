"""Local operator state for one encrypted account backup series. Never stores keys."""

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re

from agent_monitor.accounts import account_sources as sources, account_vault as vault
from agent_monitor.accounts.account_cos import open_cos
from agent_monitor.accounts.account_metadata import BackupError, require
from agent_monitor.accounts.client_store import _commit
from agent_monitor.accounts.codex_accounts import lock_file, private_dir
from agent_monitor.paths import PROJECT_ROOT

CONFIG = "未配置或配置不完整。请在指定备份机用 account-backup status 核对，不要重复建桶。"
PENDING = "上次上传结果尚未确认。请先运行 account-backup verify 读取原批次，不会再次上传。"
HISTORY = "未能核实上次保全的密钥或所属机，保留原批次。请检查原密钥和所属机配置。"


def now():
    return datetime.now(timezone.utc)


def path(root):
    return Path(root) / "state" / "account-backup" / "settings.json"


def read(path):
    require(not path.is_symlink() and not path.parent.is_symlink(), CONFIG)
    if not path.exists():
        return None
    info = path.stat()
    require(info.st_uid == os.getuid() and not info.st_mode & 0o077, CONFIG)
    record = json.loads(path.read_bytes())
    require(record["version"] == 1 and re.fullmatch(vault.BUCKET, record["bucket"])
            and type(record["daily"]) is bool and type(record["rotate"]) is bool, CONFIG)
    return record


def due(record, at):
    if not record or not record["daily"] or not record.get("ready"):
        return False
    previous = record.get("attempt")
    if previous and at - datetime.fromisoformat(previous) < timedelta(hours=1):
        return False
    if record.get("pending"):
        return True
    return not record.get("last") or vault.timestamp(record["last"]).date() < at.date()


def _digest(blob):
    return hashlib.sha256(blob).hexdigest()


class Job:
    def __init__(self, root=PROJECT_ROOT):
        self.path = path(root)
        self.record = None

    def update(self, **fields):
        self.record.update(fields)
        _commit(self.path, self.record)

    def run(self, action, *, secrets_file=None, rotate=False, latest=None, reserved=None):
        with lock_file(private_dir(self.path.parent) / ".lock"):
            self.record = rec = read(self.path)
            if action == "off":
                if rec:
                    self.update(daily=False, rotate=False)
                return
            if action == "tick" and not due(rec, now()):
                return
            if action in ("configure", "attach"):
                require(rec is None, CONFIG)
                credentials = vault.secrets(secrets_file, cloud=True)
                password = credentials.pop(vault.KEY)
                vault._cipher(password)
                with open_cos(credentials) as store:
                    self.record = dict(version=1, daily=False, rotate=False, ready=False, last=None,
                                       pending=None, machine=sources._topology()[0],
                                       secrets_file=str(Path(secrets_file).expanduser().absolute()))
                    if action == "attach":
                        vault.timestamp(latest)
                        store.bucket = store.locate()
                        store.check()
                        self._latest(store, latest)
                        data = vault.verify_copy(store, latest, password)
                        local, hub, hosts = sources._topology()
                        require(local == self.record["machine"] and
                                vault.members(data) == sorted((key, key == hub) for key in hosts), HISTORY)
                        self._latest(store, latest)
                        self.record.update(bucket=store.bucket, ready=True)
                        self.complete(latest, data)
                        return
                    self.update(bucket=store.reserve(), stage="建桶待核对")
                    store.bucket = self.record["bucket"]
                    store.create()
                    store.check()
                    require(not store.files(), CONFIG)
                    self.update(ready=True, stage="专用桶已核实")
                return
            require(rec and rec["machine"] == sources._topology()[0], CONFIG)
            if action == "resume-setup":
                require(not rec["ready"] and not rec.get("last") and not rec.get("pending")
                        and reserved == rec["bucket"], CONFIG)
                values = vault.secrets(rec["secrets_file"], cloud=True)
                vault._cipher(values.pop(vault.KEY))
                with open_cos(values) as store:
                    store.bucket = reserved
                    store.confirm_absent()
                    store.create()
                    store.check()
                    require(not store.files(), CONFIG)
                    self.update(ready=True, failed=False, stage="专用桶已核实")
                return
            require(rec["ready"] or action == "verify", CONFIG)
            if rec.get("pending"):
                require(action in ("verify", "tick"), PENDING)
            if action == "enable":
                require(rec.get("last") and not rec.get("pending"), "请先手动备份并读回一个完整批次。")
            try:
                self._run(action, rotate)
            except Exception:
                self.update(failed=True)
                raise

    @staticmethod
    def _latest(store, expected):
        names = store.files()
        require(expected in names and max(names) == expected,
                "本机记录与云端最新批次不符。请先核实原备份机和新批次，未接管或上传。")

    def _run(self, action, rotate):
        rec = self.record
        self.update(attempt=now().isoformat(), failed=True, stage="核对私有配置")
        values = vault.secrets(rec["secrets_file"], cloud=True)
        password = values.pop(vault.KEY)
        vault._cipher(password)
        with open_cos(values) as store:
            store.bucket = rec["bucket"]
            self.update(stage="核对专用桶")
            store.check()
            if not rec["ready"]:
                require(action == "verify" and not store.files(), CONFIG)
                self.update(ready=True, stage="专用桶已核实", failed=False)
                return
            pending = rec.get("pending")
            if pending:
                self.update(stage="核对未确认的原批次")
                blob = store.read(pending["name"], allow_missing=True)
                if blob is None:
                    # No automatic replay. Require two consistent reads on an
                    # explicit check before allowing a new, independent save.
                    require(action == "verify" and pending["name"] not in store.files(), PENDING)
                    self.update(pending=None, failed=True, stage="原批次未找到，未确认成功也未重传")
                    raise BackupError("原批次未找到，未重传。保留上次成功记录，可另行保存新清单。")
                require(_digest(blob) == pending["digest"], PENDING)
                data = vault.unseal(blob, password, pending["name"], bucket=store.bucket)
                self.complete(pending["name"], data)
                return
            previous = None
            if rec["last"]:
                self.update(stage="读取并验证上次清单")
                previous = vault.verify_copy(store, rec["last"], password)
                if action != "verify":
                    self._latest(store, rec["last"])
                require(rec["members"] == [list(k) for k in vault.members(previous)], HISTORY)
            else:
                require(not store.files(), HISTORY)
            if action == "verify":
                self.update(stage="上次清单已复核" if previous else "专用桶已核实，尚无清单", failed=False)
                return
            if action == "enable":
                self.update(daily=True, rotate=rotate, stage="已启用每日保全", failed=False, attempt=None)
                return
            require(action in ("tick", "save"), CONFIG)
            self.update(stage="读取所属机账号登记")
            data = sources.collect()
            if previous:
                require(vault.members(previous) == vault.members(data), HISTORY)
            at = datetime.fromisoformat(data["captured_at"])
            require(abs(at - store.time()) < timedelta(minutes=5), "本机和 COS 时间不一致，未上传。")
            require(not rec["last"] or vault.timestamp(rec["last"]) < at.replace(microsecond=0), HISTORY)
            name = vault.batch_name(at)

            def mark_pending(key, blob):
                self.update(stage="等待核实上传结果", pending=dict(name=key, digest=_digest(blob)))

            vault.publish(store, password, data, name, mark_pending, previous=rec["last"])
            self.complete(name, data)
            if action == "tick" and rec["daily"] and rec["rotate"]:
                self.update(stage="核实旧批次和保留期限", failed=True)
                deleted = vault.retire(store, password, name, now())
                self.update(stage="已读回并核对保留期限", failed=False, retired_count=len(deleted))

    def complete(self, name, data):
        self.update(last=name, pending=None, failed=False, stage="已读回并解密核实",
                    verified=now().isoformat(), members=vault.members(data))


def describe(root=PROJECT_ROOT):
    rec = read(path(root))
    if not rec:
        return "未配置账号保全，未启用每日上传。"
    daily = "已开启" if rec["daily"] else "未开启"
    policy = "保留 30 天并保护最后成功批次" if rec["rotate"] else "不删除旧件"
    lines = [f"备份机 {rec['machine']}  上海私有桶 {rec['bucket']}",
             f"每日保全{daily}，{policy}。", "最近读回成功的批次 " + (rec.get("last") or "无")]
    if rec.get("verified"):
        lines.append("当时验证时间 " + rec["verified"])
    if rec.get("pending"):
        lines.append(PENDING)
    if rec.get("failed") or not rec["ready"]:
        lines.append("尚未核实完成，停在“" + rec["stage"] + "”。请核对后运行 account-backup verify。")
        if not rec["ready"]:
            lines.append("若已核实未建成，可用 account-backup resume-setup 加原预留桶名继续。请勿重复新建。")
    else:
        lines.append(rec["stage"])
    if rec["daily"] and (not rec["last"] or now() - vault.timestamp(rec["last"]) > timedelta(days=1)):
        lines.append("过去 24 小时没有确认新清单。请检查本机采集服务及所属机连接。")
    return "\n".join(lines)
