"""Start a managed profile or observe a native agy or Grok invocation."""

import argparse
import os
import subprocess
import sys

from agent_monitor import client_registry as registry, hub_config
from agent_monitor.accounts import client_policy
from agent_monitor.accounts.client_runtime import Runtime
from agent_monitor.accounts.client_store import Store
from agent_monitor.accounts.codex_accounts import ActionError


def launch(store, pid, *, runner=subprocess.run):
    if store.client.id == "grok" and pid == "native":
        from agent_monitor.accounts import grok_terminal
        return grok_terminal.launch(store, Runtime(store), runner)
    if store.client.id == "agy" and pid == "native":
        from agent_monitor.accounts import agy_terminal
        return agy_terminal.launch(store, Runtime(store), runner)
    if not registry.valid_id(pid):
        raise ActionError("请从所属机的账号详情复制受管账号启动命令。")
    with store.acquire():
        state = store.recover()
        profile = state["profiles"].get(pid)
        if not profile:
            raise ActionError("本机没有这个账号。请核对账号所属机器和启动命令。")
        runtime = Runtime(store)
        problem = client_policy.restrictions(state, profile, runtime).get("launch")
        if problem:
            raise ActionError(problem)
        home = runtime.home(profile)
        if not home.is_dir():
            raise ActionError("账号数据目录缺失，请在所属机核对身份并恢复登录。")
        # A separate lock allows another profile's login without affecting this
        # terminal. It is acquired before releasing the owner's admission lock.
        handle = store.profile_lock(pid)
    with handle:
        adapter = runtime.adapter
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(
            ("KIMI_", "GROK_", "XAI_", "MOONSHOT_", "OPENAI_", "ANTIGRAVITY_", "AGENT_MONITOR_"))}
        if runtime.client.id == "kimi":
            env.update(adapter.native_environment(home, **runtime.options(profile)))
        elif runtime.client.id == "grok":
            env.update(GROK_HOME=str(home))
        else:
            raise ActionError("尚未验证该客户端的独立账号隔离。")
        env.pop("PYTHONPATH", None)
        command = [str(runtime.binary), *adapter.native_args(home)]
        # Recheck after acquiring the profile lease, immediately before exec.
        if runtime.client.id == "kimi":
            if not runtime.launch_verified():
                raise ActionError("客户端版本与已核验版本不一致。请核对原机版本。")
            problem = runtime.unavailable("launch", profile)
            if problem:
                raise ActionError(problem)
        if runtime.client.id == "kimi" and runner is subprocess.run:
            from agent_monitor.accounts import kimi_work
            result = kimi_work.run(store, profile, home, command, env=env, pass_fds=(handle.fileno(),))
        else:
            result = runner(command, env=env, pass_fds=(handle.fileno(),))
        return result.returncode if result.returncode >= 0 else 128 - result.returncode


def main():
    parser = argparse.ArgumentParser(prog="agent-monitor client",
        description="启动受管账号，或用 native 接入本次 agy 额度或 Grok 账号观察。")
    parser.add_argument("agent", choices=tuple(registry.CLIENTS), help="原生客户端")
    parser.add_argument("profile", help="账号详情中的配置编号，或 agy、grok 的 native")
    args = parser.parse_args()
    try:
        store = Store(registry.root_path(), registry.CLIENTS[args.agent], hub_config.local_machine() or "self")
        return launch(store, args.profile)
    except ActionError as exc:
        print(f"未启动 {args.agent}。{exc}", file=sys.stderr)
    except (ValueError, OSError, KeyError, TypeError):
        print(f"未启动 {args.agent}。请检查所属机的客户端和账号记录。", file=sys.stderr)
    except KeyboardInterrupt:
        return 130
    return 1


if __name__ == "__main__":
    sys.exit(main())
