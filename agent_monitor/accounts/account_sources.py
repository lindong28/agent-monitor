"""Collect just the selected installation's directory over existing SSH routes."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
import re
import shlex
import subprocess
import sys

from agent_monitor import hub_config
from agent_monitor.accounts.account_metadata import (
    BackupError, local_source, require, snapshot, valid_owner, validate_source,
)
from agent_monitor.snapshots.machine_config import load_machine_config

MAX_BYTES = 4 * 1024 * 1024
INCOMPLETE = "账号来源不完整。请检查各机安装版本、配置和到所属机的 SSH 连接。未轮换备份。"


def _topology():
    if not hub_config.enabled():
        return "self", "self", {"self": None}
    cfg = hub_config.configuration()
    local = hub_config.local_machine()
    machines = load_machine_config()
    hosts = {m.name: m.ssh_host for m in machines.machines}
    require(local == machines.self_machine.name and set(hosts) == set(cfg["machines"])
            and cfg["hub"] in hosts and all(valid_owner(key) for key in hosts), INCOMPLETE)
    return local, cfg["hub"], hosts


def _remote(host, mode, owner, exclude=None):
    require(isinstance(host, str) and not host.startswith("-")
            and re.fullmatch(r"(?:[A-Za-z0-9._-]+@)?[A-Za-z0-9._-]+", host), INCOMPLETE)
    require(valid_owner(owner) and mode in ("_source", "_peers"), INCOMPLETE)
    args = [mode, owner]
    if exclude:
        require(valid_owner(exclude) and mode == "_peers", INCOMPLETE)
        args.append(exclude)
    command = ["ssh", "-T", "-n", "-o", "BatchMode=yes", "-o", "ForwardAgent=no",
               "-o", "ClearAllForwardings=yes", "-o", "StrictHostKeyChecking=yes",
               "-o", "UpdateHostKeys=no", "-o", "ConnectTimeout=10",
               "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=2", host,
               'exec "$HOME/.local/bin/agent-monitor" account-backup ' + shlex.join(args)]
    # Only SSH's own access to the existing agent is needed on this machine.
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "SSH_AUTH_SOCK", "USER") if k in os.environ}
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=90 if exclude else 38, env=env)
        require(result.returncode == 0 and 0 < len(result.stdout) <= MAX_BYTES, INCOMPLETE)
        data = json.loads(result.stdout)
        require(isinstance(data, list), INCOMPLETE)
        return [validate_source(row) for row in data]
    except (OSError, ValueError, subprocess.SubprocessError, KeyError, TypeError):
        raise BackupError(INCOMPLETE) from None


def _peers(topology, exclude):
    local, hub, hosts = topology
    require(local == hub and (exclude is None or (exclude in hosts and exclude != hub)), INCOMPLETE)

    def one(name):
        if name == local:
            return local_source(name)
        values = _remote(hosts[name], "_source", name)
        require(len(values) == 1 and values[0]["owner"] == name and values[0]["codex"] is None, INCOMPLETE)
        return values[0]

    names = sorted(set(hosts) - {exclude})
    with ThreadPoolExecutor(max_workers=min(8, len(names))) as pool:
        return list(pool.map(one, names))


def export_for_ssh(mode, owner, exclude=None):
    """Private subcommands only. A human terminal never receives an unsealed dump."""
    require(os.environ.get("SSH_CONNECTION") and not sys.stdout.isatty(), INCOMPLETE)
    topology = _topology()
    local, hub, _ = topology
    if mode == "_source":
        # Standalone installations are named by their configured SSH destination on the Hub.
        require(local == "self" or (owner == local and local != hub), INCOMPLETE)
        require(exclude is None, INCOMPLETE)
        data = [local_source(owner, include_codex=False)]
    else:
        require(mode == "_peers" and owner == local and exclude is not None, INCOMPLETE)
        data = _peers(topology, exclude)
    require(topology == _topology(), INCOMPLETE)
    return data


def collect():
    topology = _topology()
    local, hub, hosts = topology
    if local == hub:
        data = _peers(topology, None)
    else:
        data = [local_source(local, include_codex=False)]
        data.extend(_remote(hosts[hub], "_peers", hub, local))
    require(topology == _topology() and sorted(row["owner"] for row in data) == sorted(hosts)
            and [row["owner"] for row in data if row["codex"] is not None] == [hub], INCOMPLETE)
    return snapshot(data, datetime.now(timezone.utc))
