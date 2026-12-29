"""Run an opted-in account backup after collection, outside the normal data and account locks."""

from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess
import sys

from agent_monitor.paths import PROJECT_ROOT


def after_collection(root=PROJECT_ROOT):
    try:
        if not (Path(root) / "state/account-backup/settings.json").exists():
            return
        from agent_monitor.accounts.account_backup_job import due, path, read
        if not due(read(path(root)), datetime.now(timezone.utc)):
            return
        allowed = ("HOME", "PATH", "TMPDIR", "LANG", "SSH_AUTH_SOCK", "USER", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE")
        result = subprocess.run([sys.executable, "-B", "-m", "agent_monitor.cli.account_backup", "_tick"],
                                cwd=root, env={k: os.environ[k] for k in allowed if k in os.environ},
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=180)
        if result.returncode == 0:
            return
    except Exception:
        pass
    print("agent-monitor: 账号备份未能核实，已保留本次采集结果。请在备份机运行 "
          "agent-monitor account-backup status。", file=sys.stderr)
