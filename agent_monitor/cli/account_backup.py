"""Operator CLI. No account provider is contacted from these actions."""

import argparse
import getpass
import json
import os
from pathlib import Path
import sys
import warnings

from agent_monitor.accounts import account_backup_job as job
from agent_monitor.accounts import account_sources as sources, account_vault as vault
from agent_monitor.accounts.account_cos import open_cos
from agent_monitor.accounts.account_metadata import BackupError, require
from agent_monitor.accounts.account_restore import Restore, selections

STEPS = {
    "keep": "本机已有相同登记或同名账号，保留现状。请在账号页核对身份和工作区。",
    "add": "新增未登录账号。请在账号页核对身份，再本人登录。",
    "native": "只找回原生登记。原生客户端仍使用本机登录，请自行核对身份。",
    "absent": "仅在空白安装上保留该客户端没有原生账号的状态。",
    "rebuild": "索引丢失，旧资料仍在。先核实未结操作与限制，新登记将停用。",
    "relist": "本机还保留原档案。仅补回清单，继续保留旧限制，并要求重新登录。",
}


def parser():
    p = argparse.ArgumentParser(prog="agent-monitor account-backup", allow_abbrev=False,
        description="只保全已登记账号的元数据，不含会话、用量、操作记录或登录材料。默认不上传。",
        epilog="备份机需安装 requirements-account-backup.txt。离线找回只需加密依赖和本人保存的恢复密码。"
               "详见 docs/public-usage.md 的账号保全说明。")
    commands = p.add_subparsers(dest="action", required=True)

    def command(name, help_text):
        return commands.add_parser(name, help=help_text, description=help_text, allow_abbrev=False)

    cfg = command("configure", "新建一个上海专用私有桶，核对后保存本机配置。不会上传。")
    cfg.add_argument("--secrets-file", required=True, type=Path, help="仅本人可读的变量文件。不会执行文件内容。")
    cfg.add_argument("--create-private-bucket", action="store_true", required=True, help="确认新建私有桶，可能产生费用。")
    resume = command("resume-setup", "仅在原操作确认未建成后继续同一预留名称，可能产生费用。")
    resume.add_argument("reserved", help="status 中的原预留桶名。先运行 verify，结果不明时不要继续。")
    attach = command("attach", "换机后接管原专用桶。核对最新批次后只保存本机配置，不上传或删除。")
    attach.add_argument("latest", help="list 所列的最新批次文件名。请先独立取回并解密核实。")
    attach.add_argument("--secrets-file", required=True, type=Path, help="私有变量文件，含原恢复密码和 COS 访问配置。")
    attach.add_argument("--previous-writer-stopped", action="store_true", required=True,
                        help="确认原备份机已停用保全或失去写权限。不能确定时请只下载，不接管。")
    command("status", "查看本机上次核实的批次和失败阶段，不访问云端。")
    save = command("save", "手动上传一份加密清单并读回，不删除旧件。")
    save.add_argument("--key-saved", action="store_true", required=True, help="确认已在清单之外保存恢复密码。")
    command("verify", "从 COS 读回待核批次或最近一次清单，不重传。")
    enable = command("enable", "在本机正常采集后每日备份，需要先完成一次手动保全。")
    enable.add_argument("--rotate", action="store_true", help="确认能独立解锁后，允许新批次核实成功时清理满 30 天的旧件。")
    command("off", "关闭本机后续自动保全和轮换，保留已有清单。")
    listing = command("list", "列出上海专用私有桶中的批次名，不上传或解密。")
    download = command("download", "从上海专用私有桶取回指定批次的密文。")
    for reader in (listing, download):
        reader.add_argument("--secrets-file", type=Path,
                            help="新机可指定本人 COS 的私有变量文件，仅查找唯一专用桶，不依赖旧机状态。")
    download.add_argument("batch", help="原批次文件名，见 status 或 COS 目录。")
    download.add_argument("--directory", required=True, type=Path, help="保存密文的现有目录，不覆盖同名文件。")
    for name, text in (("inspect", "离线核实清单，在私有终端查看账号及行号。"),
                       ("restore", "离线预览或找回指定一行，其他账号和删除保持原样。")):
        part = command(name, text)
        part.add_argument("file", type=Path, help="下载的清单，请保留原文件名。")
        part.add_argument("--secrets-file", type=Path, help="只读其中的恢复密码，省略时在私有终端输入。")
        if name == "restore":
            part.add_argument("--row", required=True, help="inspect 所列的一行。")
            part.add_argument("--confirm", help="预览给出的确认编号，不填只预览。")
            mode = part.add_mutually_exclusive_group()
            mode.add_argument("--relist", action="store_true", help="核对原档案后确认仅补回 Codex 登记。")
            mode.add_argument("--rebuild", action="store_true", help="核对丢失的索引后确认停用重建。")
    return p


def _password(path):
    if path:
        return vault.secrets(path)[vault.KEY]
    require(sys.stdin.isatty() and sys.stderr.isatty(), "请从私有终端输入恢复密码，或指定受保护的变量文件。")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return getpass.getpass("账号清单恢复密码（不回显） ")


def _label(source, agent, row):
    if not row:
        return f"{source['owner']}  {agent}  原生账号已移除"
    who = row.get("name") or row.get("email")
    identity = row.get("identity") or {}
    detail = [identity.get("email") or row.get("observed_email"), row.get("region"),
              row.get("account_id") or identity.get("account_id"), identity.get("workspace")]
    status = "停用" if row["disabled"] else "需重新核实"
    if row["restricted"]:
        status += "，原机有限制"
    return "  ".join(v for v in [source["owner"], agent, who, *detail, status] if v)


def offline(args):
    data = vault.read_copy(args.file, _password(args.secrets_file))
    if args.action == "inspect":
        print(f"已解密核实 {data['captured_at']}，共 {len(data['sources'])} 台。未更改账号。")
        for key, row in selections(data).items():
            print(key, _label(*row))
        print("请用 restore 指定文件和 --row 预览单个账号。未配置的原生默认项无需找回。")
        return
    action = Restore(data, args.row)
    kind, token = action.preview()
    require((not args.relist or kind == "relist") and (not args.rebuild or kind == "rebuild"),
            "当前行不适用所选模式。请从这份清单重新预览。")
    print(_label(action.source, action.agent, action.row), "→", action.owner)
    if not args.confirm:
        print("仅预览。", STEPS[kind])
        if kind != "keep":
            more = {"relist": " --relist", "rebuild": " --rebuild"}.get(kind, "")
            print("确认找回这一项时，在原命令后追加 --confirm " + token + more)
        return
    action.apply(args.confirm, relist=args.relist, rebuild=args.rebuild)
    print("已保存所选登记。没有导入登录材料或发送许可。请到本机账号页核对。")


def retrieve(args):
    if args.action == "download":
        vault.timestamp(args.batch)
        require(args.directory.is_dir(), "没有下载。请在 --directory 指定可访问的现有目录，再取回该批次。")
        destination = args.directory / args.batch
        require(not os.path.lexists(destination), "没有下载。目录内有同名文件，请先用 inspect 核实原件，或改用另一目录。")
    bucket = None
    path = args.secrets_file
    if not path:
        rec = job.read(job.path(job.PROJECT_ROOT))
        require(rec and rec.get("ready"), job.CONFIG)
        bucket, path = rec["bucket"], rec["secrets_file"]
    with open_cos(vault.secrets(path, cloud=True, key=False)) as store:
        store.bucket = bucket or store.locate()
        store.check()
        if args.action == "list":
            files = store.files()
            print(f"找到 {len(files)} 个批次，按文件名从新到旧列出。请下载并用 inspect 核实内容。")
            for name in sorted(files, reverse=True):
                print(name)
            return
        data = store.read(args.batch)
    with os.fdopen(os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as target:
        target.write(data)
        target.flush()
        os.fsync(target.fileno())
    print("已保存密文", args.batch, "。请在独立环境使用 account-backup inspect 核实。")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    os.umask(0o077)
    # Extra wheels are separate from the managed runtime and never loaded by the dashboard.
    extra = Path.home() / ".local/share/agent-monitor/account-backup" / sys.implementation.cache_tag
    if extra.is_dir():
        sys.path.append(str(extra))
    try:
        if argv and argv[0] in ("_source", "_peers"):
            require(len(argv) == (2 if argv[0] == "_source" else 3), sources.INCOMPLETE)
            print(json.dumps(sources.export_for_ssh(*argv), ensure_ascii=True))
            return 0
        if argv == ["_tick"]:
            job.Job().run("tick")
            return 0
        args = parser().parse_args(argv)
        if args.action in ("inspect", "restore"):
            offline(args)
        elif args.action in ("list", "download"):
            retrieve(args)
        else:
            if args.action != "status":
                job.Job().run(args.action, secrets_file=getattr(args, "secrets_file", None),
                              rotate=getattr(args, "rotate", False), latest=getattr(args, "latest", None),
                              reserved=getattr(args, "reserved", None))
            print(job.describe())
            if args.action == "off":
                print("本机后续自动上传和轮换已关闭。")
        return 0
    except BackupError as exc:
        print(str(exc), file=sys.stderr)
    except (KeyboardInterrupt, EOFError):
        print("操作中断。请先核对账号页或 account-backup status，勿重复提交。", file=sys.stderr)
    except Exception:
        # SDK exceptions may echo signed URLs, account IDs, headers or response fragments.
        print("无法核实本次结果。请检查文件及权限，核对账号页或 account-backup status 后再继续。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
