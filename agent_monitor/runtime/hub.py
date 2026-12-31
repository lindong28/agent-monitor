"""Opt-in hub deployment; collection and API execution remain local to each Mac."""

from pathlib import Path as _LogPath
from agent_monitor.runtime import service_logs
service_logs.initialize(_LogPath(__file__).resolve().parents[2])

import argparse
import contextlib
from agent_monitor.runtime import deployment_guard
import fcntl
import json
import os
import plistlib
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from agent_monitor.runtime import service_runtime
from agent_monitor.quota.quota_messages import write_message as _write_quota_message
from agent_monitor import hub_config
from agent_monitor.paths import PROJECT_ROOT


ROOT = PROJECT_ROOT
WEB_LABEL = "com.agent-monitor.hub"
QUOTA_REQUEST_TIMEOUT = 120
QUOTA_KICK_INTERVAL = 2
QUOTA_POLL_INTERVAL = 0.1


def configuration(path=None):
    return hub_config.configuration(path)


def local_machine():
    return hub_config.local_machine()


def enabled():
    return hub_config.enabled()


def is_hub():
    return hub_config.is_hub()


def origin():
    return hub_config.origin()


def interval():
    return hub_config.interval()


def native_quota_last_check(*, root=None):
    root = Path(root) if root is not None else ROOT
    stamp = root / "state" / "quota-collection-at"
    try:
        return float(stamp.read_text())
    except (FileNotFoundError, ValueError):
        return 0


def native_quota_due(*, root=None, now=None):
    current = time.time() if now is None else now
    return current - native_quota_last_check(root=root) >= hub_config.quota_interval()


def quota_due(*, root=None, now=None):
    from agent_monitor.quota import egress_recheck
    root = Path(root) if root is not None else ROOT
    return regular_quota_due(root=root, now=now) or egress_recheck.due(root, now)


def regular_quota_due(*, root=None, now=None):
    return native_quota_due(root=root, now=now) or managed_quota_due(root=root, now=now)


def managed_quota_due(*, root=None, now=None):
    from agent_monitor.quota import quota_settings, quota_service
    from agent_monitor.accounts.upstream_controls import Controls
    from datetime import datetime
    root = Path(root) if root is not None else ROOT
    if Controls(root / "state/upstream_controls").current("codex").get("pause"):
        return False
    cached = quota_service.read_cache(root / "state/quota_snapshot.json").get("codex") or {}
    rows = [cached, *cached.get("managed_accounts", [])]
    for item in quota_settings.read(root)["accounts"]:
        if not item.get("effective_enabled", item["enabled"]):
            continue
        matching = [row for row in rows if (row.get('account_id'), row.get('account_label')) == (item['account_id'], item['account_label'])]
        previous = max(matching, key=lambda row: quota_service.refresh_check_time(row) or '', default={})
        try:
            age = (time.time() if now is None else now) - datetime.fromisoformat(quota_service.refresh_check_time(previous)).timestamp()
            if age < hub_config.quota_interval():
                continue
        except (KeyError, ValueError, TypeError):
            pass
        if not item.get("usage_error"):
            from agent_monitor.quota import quota_coordination
            if quota_coordination.coverage(root, item["account_id"], item["account_label"],
                    last_used_at=item.get("last_used_at"), coverage_required_after=item.get("coverage_required_after"),
                    interval_seconds=hub_config.quota_interval(), now=now, local_readings=rows):
                continue
        return True
    return False


def mark_quota_collected(*, root=None, now=None):
    root = Path(root) if root is not None else ROOT
    stamp = root / "state" / "quota-collection-at"
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(str(time.time() if now is None else now))


def scheduled_quota(root, *, use_cache, blocked_accounts=None):
    """One nonblocking machine round, including publication and the native clock."""
    from agent_monitor.quota import quota_service

    stamp = root / "state/quota-collection-at"
    stamp.parent.mkdir(parents=True, exist_ok=True)
    with stamp.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # The owner may still be validating or committing the result.
            # Use the normal passive path, preserving identity and hold checks.
            return quota_service.rate_limits(root=root, use_cache=use_cache), False
        native_requested = native_quota_due(root=root)
        result = quota_service.rate_limits(
            refresh=True, root=root, use_cache=use_cache, scheduled=True, automatic=True,
            regular_native=native_requested,
            managed_refresh=hub_config.managed_quota_auto_refresh(),
            **({"blocked_accounts": blocked_accounts} if blocked_accounts else {}))
        if native_requested:
            mark_quota_collected(root=root)
        return result, True


class QuotaRequestError(RuntimeError):
    pass


def _quota_message(path):
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}




def _pending_quota_request():
    state = ROOT / "state"
    request = _quota_message(state / "quota-refresh-request-v2.json")
    version = "-v2" if request else ""
    if not request:
        request = _quota_message(state / "quota-refresh-request.json")
    nonce = request.get("nonce")
    if not isinstance(nonce, str) or not re.fullmatch(r"[0-9a-f]{32}", nonce):
        return None
    if _quota_message(state / ("quota-refresh-receipt" + version + ".json")).get("nonce") == nonce:
        return None
    from agent_monitor.quota.quota_recovery import validate_exclusions
    exclusions = request.get("blocked_accounts", {}) if version else {}
    validate_exclusions(exclusions)
    return {"nonce": nonce, "version": version, "blocked_accounts": exclusions}


def _pending_quota_nonce():
    request = _pending_quota_request()
    return request["nonce"] if request else None


def _kick_quota_collector(deadline):
    target = "gui/%s/com.agent-monitor.rollup" % os.getuid()

    def run(*args):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise QuotaRequestError("GUI 配额刷新超时，请重新刷新。")
        return subprocess.run(["launchctl", *args, target], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True, timeout=min(10, remaining))

    loaded = run("print")
    if loaded.returncode:
        raise QuotaRequestError("GUI 配额采集器不可用，请登录这台 Mac 并检查采集器安装。")
    arguments = []
    in_arguments = False
    for line in loaded.stdout.splitlines():
        line = line.strip()
        if line == "arguments = {":
            in_arguments = True
        elif in_arguments:
            if line == "}":
                break
            arguments.append(line)
    if arguments != [str(ROOT / "agent-monitor"), "collect"]:
        raise QuotaRequestError("已加载的 GUI 配额采集器属于另一条命令，请重新运行本 checkout 的安装脚本。")
    kicked = run("kickstart")
    if kicked.returncode:
        raise QuotaRequestError("GUI 配额采集器无法启动，请检查这台 Mac 的登录会话后重新刷新。")


def request_quota_refresh(*, timeout=QUOTA_REQUEST_TIMEOUT, blocked_accounts=None):
    """Serialize SSH requests, leaving the collector and rollup lock independent."""
    deadline = time.monotonic() + timeout
    state = ROOT / "state"
    # Old collectors must never execute a request whose exclusions they ignore.
    version = "-v2" if blocked_accounts else ""
    request = state / ("quota-refresh-request" + version + ".json")
    receipt = state / ("quota-refresh-receipt" + version + ".json")
    nonce = uuid.uuid4().hex
    try:
        state.mkdir(parents=True, exist_ok=True)
        with (state / "quota-refresh-request.lock").open("a") as lock:
            while True:
                if time.monotonic() >= deadline:
                    raise QuotaRequestError("GUI 配额刷新在等待另一个请求时超时，请重新刷新。")
                try:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    time.sleep(min(QUOTA_POLL_INTERVAL, max(0, deadline - time.monotonic())))
            try:
                _write_quota_message(request, {"nonce": nonce, **({"blocked_accounts": blocked_accounts} if version else {})})
                next_kick = 0
                while time.monotonic() < deadline:
                    acknowledgement = _quota_message(receipt)
                    limits = acknowledgement.get("rate_limits")
                    if (acknowledgement.get("nonce") == nonce and isinstance(limits, dict)
                            and (not blocked_accounts or acknowledgement.get("blocked_accounts") == blocked_accounts)
                            and set(limits) == {"claude", "codex"}
                            and all(isinstance(block, dict) for block in limits.values())
                            and time.monotonic() < deadline):
                        return limits
                    if time.monotonic() >= next_kick:
                        _kick_quota_collector(deadline)
                        next_kick = time.monotonic() + QUOTA_KICK_INTERVAL
                    time.sleep(min(QUOTA_POLL_INTERVAL, max(0, deadline - time.monotonic())))
                raise QuotaRequestError("GUI 配额刷新超时，请重新刷新。")
            finally:
                if _quota_message(request).get("nonce") == nonce:
                    request.unlink(missing_ok=True)
    except (OSError, subprocess.SubprocessError) as exc:
        raise QuotaRequestError("GUI 配额刷新未能完成，请检查这台 Mac 的采集器后重新刷新。") from exc














def _collection_timer():
    """Only the running launchd job may service a missed timer tick."""
    from agent_monitor.runtime import rollup_service
    try:
        job = rollup_service.owned_definition(rollup_service.plist_path())
        if not job or job["ProgramArguments"][-1] != "collect":
            return None
        seconds = job.get("StartInterval")
        if type(seconds) is not int or seconds <= 0:
            return None
        loaded = rollup_service.loaded_info(job) or {}
        # The CLI shell owns the launchd job and waits for this Python process.
        if (loaded.get("pid") in {str(os.getpid()), str(os.getppid())}
                and loaded.get("run interval") == f"{seconds} seconds"):
            return seconds
    except (OSError, ValueError):
        pass
    return None


def collect():
    """Save local statistics independently of any optional backup transfer."""
    from agent_monitor.accounting import rollup
    from agent_monitor.accounts import settled_resume
    from agent_monitor.accounts.upstream_controls import Controls

    settled_resume.settle_scheduled(Controls(ROOT / "state/upstream_controls"))
    quota_due_now = quota_due(root=ROOT)
    stopping = threading.Event()
    queried = threading.Event()
    failures = []

    def query(request):
        from agent_monitor.quota import quota_service
        if request is None:
            _, collected = scheduled_quota(ROOT, use_cache=enabled())
            if collected:
                queried.set()
            return
        # Capture the complete request once: timeout cleanup/replacement cannot
        # convert an already admitted restricted request into an unrestricted one.
        nonce, version, exclusions = request["nonce"], request["version"], request["blocked_accounts"]
        # Provider refresh has its own deadlines and persists its observed state.
        limits = quota_service.rate_limits(refresh=True, use_cache=enabled(), root=ROOT,
                                           managed_refresh=hub_config.managed_quota_auto_refresh(), scheduled=False, automatic=False,
                                           **({"blocked_accounts": exclusions} if exclusions else {}))
        _write_quota_message(ROOT / "state" / ("quota-refresh-receipt" + version + ".json"),
                             {"nonce": nonce, "rate_limits": limits, **({"blocked_accounts": exclusions} if version else {})})
        mark_quota_collected(root=ROOT)
        queried.set()

    def scheduled_clients():
        if (ROOT / "state/client-accounts").is_dir():
            from agent_monitor.accounts.client_accounts import refresh_scheduled
            refresh_scheduled(ROOT)

    def serve_quota():
        try:
            request = _pending_quota_request()
            if quota_due_now or request is not None:
                query(request)
            if request is None:
                scheduled_clients()
            # launchd does not start another copy while the statistics writer
            # is busy. Coalesce elapsed ticks and keep explicit requests first.
            cadence = _collection_timer() if not stopping.is_set() else None
            next_tick = time.monotonic() + cadence if cadence else None
            while not stopping.wait(QUOTA_POLL_INTERVAL):
                request = _pending_quota_request()
                if request is not None:
                    query(request)
                elif next_tick is not None and time.monotonic() >= next_tick:
                    if quota_due(root=ROOT) and not stopping.is_set():
                        query(None)
                    if not stopping.is_set():
                        scheduled_clients()
                    next_tick = time.monotonic() + cadence
        except Exception as exc:
            failures.append(exc)

    # The collector owns this thread and joins it before exiting. Requests can
    # arrive while rollup holds its lock; quota reads do not require that lock.
    worker = threading.Thread(target=serve_quota, name="agent-monitor-gui-quota")
    worker.start()
    try:
        result = rollup.run()
        # The optional transfer can outlast the deadline of a GUI quota
        # request. Keep serving that independent channel until it returns.
        from agent_monitor.runtime.account_backup import after_collection
        after_collection(ROOT)
    finally:
        stopping.set()
        worker.join()
    if failures:
        raise failures[0]
    print("agent-monitor collection: local statistics saved; Quota %s. Central transfer is independent."
          % ("cycle processed (see account outcomes)" if queried.is_set() else "using its hourly schedule"))
    return result


def web_plist(root, python, *, ssh_auth_sock=None, path=None):
    root = Path(root)
    env = {"PYTHONPATH": str(root), "PATH": path or os.defpath,
           "AGENT_MONITOR_DEPLOYMENT_SIGNATURE": service_runtime.signature(root)}
    socket = Path(ssh_auth_sock or "")
    # Apple creates this socket for each login session. Pinning it in a plist
    # overrides launchd's fresh environment after a reboot. Custom agents keep
    # their explicit path (for example, the stable 1Password agent socket).
    apple_session_socket = (
        socket.name == "Listeners"
        and socket.parent.name.startswith("com.apple.launchd.")
        and str(socket.parent.parent) in ("/var/run", "/private/var/run", "/tmp", "/private/tmp")
    )
    if ssh_auth_sock and not apple_session_socket:
        env["SSH_AUTH_SOCK"] = ssh_auth_sock
    return {
        "Label": WEB_LABEL,
        "ProgramArguments": [str(python), "-m", "agent_monitor.runtime.hub", "serve"],
        "WorkingDirectory": str(root), "RunAtLoad": True, "KeepAlive": True,
        "ThrottleInterval": 10,
        "EnvironmentVariables": env,
        "StandardOutPath": str(root / "state" / "hub.log"),
        "StandardErrorPath": str(root / "state" / "hub.log"),
    }


def owned_web_definition(value, *, root=None):
    """Recognize this checkout's current or pre-package Hub launch recipe."""
    root = ROOT if root is None else Path(root)
    argv = value.get("ProgramArguments", [])
    return (value.get("Label") == WEB_LABEL and isinstance(argv, list)
            and len(argv) >= 2 and (
                argv[1:] == [str(root / "hub.py"), "serve"]
                or argv[1:] == ["-m", "agent_monitor.runtime.hub", "serve"]
                and value.get("WorkingDirectory") == str(root)))


def install_web():
    if not is_hub():
        stop_web(uninstall=True)
        print("agent-monitor hub: client configured; local collection stays active.")
        return
    plist_dir = Path.home() / "Library" / "LaunchAgents"
    dest = plist_dir / (WEB_LABEL + ".plist")
    plist = web_plist(ROOT, sys.executable, ssh_auth_sock=os.environ.get("SSH_AUTH_SOCK"),
                      path=os.environ.get("PATH"))
    expected = plist["EnvironmentVariables"]["AGENT_MONITOR_DEPLOYMENT_SIGNATURE"]
    read_health = lambda: service_runtime.read_health(
        "http://127.0.0.1:%s/api/health?asset_watch=1" % configuration()["port"])
    domain = "gui/%s" % os.getuid()
    previous = plistlib.loads(dest.read_bytes()) if dest.exists() or dest.is_symlink() else None
    if previous and not owned_web_definition(previous):
        raise ValueError("hub launchd job belongs to another checkout; incumbent preserved")
    loaded = subprocess.run(["launchctl", "print", domain + "/" + WEB_LABEL],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=10)
    if loaded.returncode not in (0, 113):
        raise ValueError("cannot inspect loaded hub job; incumbent and startup definition preserved")
    if loaded.returncode == 0:
        # A matching on-disk owner alone does not establish the loaded job's owner.
        if service_runtime.arguments(loaded.stdout) != (previous or plist)["ProgramArguments"]:
            raise ValueError("loaded hub job owner differs; incumbent preserved")
        if previous == plist and service_runtime.matches(read_health(), ROOT, expected):
            print("agent-monitor hub: target source/configuration already serving; existing process retained.")
            return
        subprocess.run(["launchctl", "bootout", domain + "/" + WEB_LABEL], check=True, timeout=15)
    plist_dir.mkdir(parents=True, exist_ok=True)
    candidate = dest.with_suffix(".plist.new")
    candidate.write_bytes(plistlib.dumps(plist))
    candidate.chmod(0o600)
    candidate.replace(dest)
    for attempt in range(1, 4):
        try:
            subprocess.run(["launchctl", "bootstrap", domain, str(dest)], check=True, timeout=15)
            break
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            # A timeout has an uncertain outcome; do not blindly repeat it.
            if isinstance(exc, subprocess.CalledProcessError) and attempt < 3:
                time.sleep(1)
                continue
            prior = "Previous job was unloaded. " if loaded.returncode == 0 else ""
            raise RuntimeError(
                "agent-monitor hub: %sbootstrap did not confirm a replacement after %s attempt(s); "
                "service availability is unverified. Inspect 'launchctl print %s/%s' "
                "before retrying 'agent-monitor start'." % (prior, attempt, domain, WEB_LABEL)
            ) from exc
    service_runtime.wait_for_identity(read_health, ROOT, expected)
    print("agent-monitor hub: target source/configuration confirmed through local HTTP; browser and source admission still need verification.")


def stop_web(*, uninstall=False):
    dest = Path.home() / "Library" / "LaunchAgents" / (WEB_LABEL + ".plist")
    previous = plistlib.loads(dest.read_bytes()) if dest.exists() or dest.is_symlink() else None
    if previous and not owned_web_definition(previous):
        raise ValueError("hub launchd job belongs to another checkout; incumbent preserved")
    target = "gui/%s/%s" % (os.getuid(), WEB_LABEL)
    loaded = subprocess.run(["launchctl", "print", target], stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, timeout=10)
    if loaded.returncode != 0:
        if loaded.returncode != 113:
            raise ValueError("cannot inspect loaded hub job; startup definition preserved")
    else:
        expected = previous["ProgramArguments"] if previous else [sys.executable, "-m", "agent_monitor.runtime.hub", "serve"]
        if service_runtime.arguments(loaded.stdout) != expected:
            raise ValueError("loaded hub job owner differs; incumbent preserved")
        subprocess.run(["launchctl", "bootout", target], check=True, timeout=15)
    if uninstall:
        dest.unlink(missing_ok=True)
        print("agent-monitor hub: launchd service removed. Local collectors and saved data are preserved.")
    else:
        print("agent-monitor hub: stopped. Local collectors and saved data remain available.")


def status_web():
    dest = Path.home() / 'Library/LaunchAgents' / (WEB_LABEL + '.plist')
    previous = plistlib.loads(dest.read_bytes()) if dest.exists() or dest.is_symlink() else None
    expected_args = [sys.executable, '-m', 'agent_monitor.runtime.hub', 'serve']
    if previous:
        expected_args = previous.get('ProgramArguments', [])
        if not owned_web_definition(previous):
            raise ValueError('hub startup definition belongs to another checkout or is unrecognized')
    result = subprocess.run(['launchctl', 'print', 'gui/%s/%s' % (os.getuid(), WEB_LABEL)],
                            capture_output=True, text=True, timeout=10)
    if result.returncode == 113:
        print('agent-monitor hub: not loaded; dashboard availability is unverified. Run agent-monitor start to enable it.')
        return 1
    if result.returncode or service_runtime.arguments(result.stdout) != expected_args:
        raise ValueError('hub loaded ownership/state is unverified; inspect launchctl before changing it')
    health = service_runtime.read_health('http://127.0.0.1:%s/api/health?asset_watch=1' % configuration()['port'])
    if not service_runtime.matches(health, ROOT, service_runtime.signature(ROOT)):
        print('agent-monitor hub: loaded; target HTTP source/configuration is unverified. Inspect state/hub.log and rerun deployment.')
        return 1
    print('agent-monitor hub: loaded; local HTTP confirms the target source/configuration. Browser and collection results are not checked.')
    return 0


def serve():
    if not is_hub():
        raise ValueError("only the configured hub may run the central service")
    from agent_monitor import http_server as server
    cfg = configuration()
    sys.argv = [str(ROOT / "agent_monitor/http_server.py"), "--host", "0.0.0.0", "--port", str(cfg["port"])]
    server.main()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["configure", "install-web", "stop-web", "uninstall-web", "status-web", "serve", "collect", "url", "interval", "role"])
    parser.add_argument("machine", nargs="?")
    args = parser.parse_args()
    try:
        guard = deployment_guard.mutation_guard(ROOT) if args.command in ('configure', 'install-web', 'stop-web', 'uninstall-web') else contextlib.nullcontext()
        with guard:
            if args.command == "configure":
                if args.machine not in configuration()["machines"]:
                    raise ValueError("configure requires a machine listed in hub.json")
                hub_config.MACHINE_PATH.parent.mkdir(parents=True, exist_ok=True)
                hub_config.MACHINE_PATH.write_text(args.machine + "\n")
                print("agent-monitor hub: %s configured; services have not yet been installed." % args.machine)
            elif args.command == "install-web":
                install_web()
            elif args.command == "stop-web":
                stop_web()
            elif args.command == "uninstall-web":
                stop_web(uninstall=True)
            elif args.command == "status-web":
                return status_web()
            elif args.command == "serve":
                serve()
            elif args.command == "collect":
                collect()
            elif args.command == "url":
                print(origin() or "")
            elif args.command == "interval":
                print(interval())
            elif args.command == "role":
                print("hub" if is_hub() else "client" if enabled() else "standalone")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        hint = ("Inspect state/rollup-daemon.log and agent-monitor service status; fix the reported collection failure before retrying."
                if args.command == "collect" else "Check hub.json and the affected service status before rerunning its management command.")
        print("agent-monitor hub: failed — %s. %s" % (exc, hint), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
