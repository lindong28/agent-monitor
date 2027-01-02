#!/usr/bin/env python3
"""Check local Agent Monitor trends, quota navigation or Hub snapshot progress."""
import argparse
import hashlib
from http.client import HTTPConnection, HTTPException
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
from uuid import uuid4


PROJECT = Path(__file__).resolve().parents[1]
PROBE = Path(__file__).with_name("overview_release_probe.js")
BUCKET_ZONE = timezone(timedelta(hours=8))


class CheckError(Exception):
    pass


def local_origin(value):
    url = urlsplit(value)
    if (url.scheme != "http" or url.hostname not in ("127.0.0.1", "::1")
            or url.username is not None or url.password is not None
            or url.path not in ("", "/") or url.query or url.fragment or not url.port):
        raise ValueError("supply a numeric loopback HTTP origin with an explicit port")
    # location.origin drops leading zeroes and the default HTTP port.
    host = "[::1]" if url.hostname == "::1" else url.hostname
    return f"http://{host}" + (f":{url.port}" if url.port != 80 else "")


def report_range(range_name, observed, first_day, last_day):
    try:
        dates = [date.fromisoformat(item) for item in observed["dates"]]
        start, end = (date.fromisoformat(observed[key]) for key in ("start", "end"))
    except (KeyError, ValueError, TypeError) as exc:
        raise CheckError("invalid trend dates") from exc
    window = int(range_name[:-1])
    if (not dates or dates != sorted(set(dates)) or len(dates) > window
            or not first_day <= end <= last_day or start != end - timedelta(days=window - 1)
            or dates[0] < start or dates[-1] > end):
        raise CheckError(f"{range_name}: trend dates outside the selected window or out of order")
    return {"rows": len(dates), "first_date": dates[0].isoformat(), "last_date": dates[-1].isoformat()}


def process_identity(pid):
    # The CLI daemon detaches from its launcher. Pair its PID (from our private
    # socket directory) with the process start time and executable before signalling.
    result = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "lstart=,comm="],
                            capture_output=True, timeout=3)
    return result.stdout.strip() if result.returncode == 0 else None


def reap_owned(pid, identity):
    for action in (None, signal.SIGTERM, signal.SIGKILL):
        if process_identity(pid) != identity:
            return
        if action:
            try:
                os.kill(pid, action)
            except ProcessLookupError:
                return
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if process_identity(pid) != identity:
                return
            time.sleep(0.1)
    raise CheckError("private browser process did not exit")


def quota_renderer():
    source = (PROJECT / "web/quota.js").read_text()
    start = source.find("function createQuota(dependencies)")
    end = source.rfind("});")
    if start < 0 or end <= start:
        raise CheckError("cannot identify the installed quota renderer")
    return hashlib.sha256(source[start:end + 1].encode()).hexdigest()


def report_client_mismatch(read):
    if read("window.releaseClientRowsMismatch?.()") is True:
        raise CheckError("Overview client account rows did not match the observed directory. "
                         "Check the machine, profile, displayed name and setup entries.")


def quota_check(command, read, deadline, renderer):
    """Select inside the page. Only aggregate results cross the browser boundary."""
    def step(name, provider=""):
        budget = min(14000, int((deadline - time.monotonic()) * 1000))
        if budget <= 0:
            raise CheckError("quota navigation exceeded the check deadline")
        result = read(f"window.releaseQuota?.('{name}', '{provider}', {budget})")
        count = result.get("count") if isinstance(result, dict) else None
        if name == "source" and type(count) is int and count == 0 and result.get("history") is True:
            return 0
        if type(count) is not int or count < (0 if name == "diagnostics" else 1):
            reason = result.get("error") if isinstance(result, dict) else None
            if reason == "required content did not appear":
                report_client_mismatch(read)
            # Never echo page data or addresses, even from a redirected page.
            if reason not in {"no visible member with machine detail", "observed endpoint unavailable",
                              "overview member and detail link disagree", "wrong machine detail",
                              "hidden or inconsistent source facts", "incomplete account directory",
                              "saved account history does not match",
                              "hidden page", "account card identity or visibility mismatch",
                              "page attempted a non-reader request", "loaded quota renderer differs from release",
                              "account count does not match", "page script error", "page request failed",
                              "missing, hidden or misdirected link", "unexpected quota page"}:
                reason = "required content did not appear"
            raise CheckError(f"{provider or 'quota'} {name}: {reason}")
        if name != "accounts":
            command("scrollintoview", "[data-release-link]")
            command("click", "[data-release-link]")
        return count

    sources = {}
    history = []
    for provider in ("claude", "codex"):
        if step("source", provider):
            sources[provider] = step("detail", provider)
        else:
            history.append(provider)
            sources[provider] = 0
    if not any(sources.values()):
        raise CheckError("no current machine detail to verify")
    step("back")
    records = step("diagnostics")
    cards = step("accounts")
    return {"status": "passed", "mode": "observed", "member_details": sources,
            "history_only": history, "diagnostic_rows": records, "account_cards": cards, "renderer_sha256": renderer}


def run_check(url, agent_browser, chrome, root, sockets, *, quota=False):
    config = root / "config.json"
    config.write_text("{}")
    probe = root / "probe.js"
    script = PROBE.with_name("quota_release_probe.js") if quota else PROBE
    renderer = quota_renderer() if quota else None
    arguments = [url, renderer] if quota else [url]
    reader = PROBE.with_name("release_reads.js").read_text()
    probe.write_text("(" + script.read_text() + ")(..." + json.dumps(arguments) + ",(" + reader + "));")

    # The public CLI owns the browser when domain restrictions are active.
    # Capture only the process started by this private launcher.
    launcher = root / "chrome"
    browser_pid = root / "chrome.pid"
    launcher.write_text(
        "#!/bin/sh\n"
        "for arg do case \"$arg\" in --no-sandbox|--no-sandbox=*|--disable-setuid-sandbox|"
        "--disable-setuid-sandbox=*) exit 1;; esac; done\n"
        f"echo $$ > {shlex.quote(str(browser_pid))}\nexec {shlex.quote(chrome)} \"$@\"\n"
    )
    launcher.chmod(0o700)
    env = {name: os.environ[name] for name in ("PATH", "LANG") if name in os.environ}
    env.update(HOME=str(root), TMPDIR=str(root), XDG_CONFIG_HOME=str(root),
               AGENT_BROWSER_SOCKET_DIR=str(sockets), AGENT_BROWSER_IDLE_TIMEOUT_MS="45000",
               AGENT_BROWSER_DEFAULT_TIMEOUT="35000",
               AGENT_BROWSER_ARGS="--mute-audio,--use-mock-keychain,--password-store=basic,"
                                  "--disable-background-networking,--disable-component-update,--disable-sync")
    session = "overview-" + uuid4().hex[:10]
    pid_file = sockets / (session + ".pid")
    owned = []
    started = time.monotonic()
    cli = [agent_browser, "--session", session, "--config", str(config), "--executable-path",
           str(launcher), "--init-script", str(probe), "--allowed-domains", urlsplit(url).hostname, "--json"]
    try:
        def command(*args):
            remaining = max(0.1, 120 - (time.monotonic() - started))
            result = subprocess.run(cli + list(args), env=env, cwd=root, stdin=subprocess.DEVNULL,
                                    capture_output=True, timeout=min(40, remaining))
            if result.returncode:
                raise CheckError(f"agent-browser {args[0]} failed (exit {result.returncode})")
            try:
                message = json.loads(result.stdout)
                if message["success"]:
                    return message["data"]
            except (ValueError, KeyError):
                pass
            raise CheckError(f"agent-browser {args[0]} returned no valid result")

        def read(expression):
            return command("eval", expression).get("result")

        def observe(range_name, visible=False):
            predicate = f"window.releaseOverview?.result('{range_name}', {json.dumps(visible)})"
            # Let the page end the wait even for a stale table. This leaves the
            # daemon available for the final readout and orderly close.
            deadline_ms = int(time.time() * 1000) + 28000
            try:
                command("wait", "--fn", f"({predicate}) || Date.now() >= {deadline_ms}")
            except (CheckError, subprocess.TimeoutExpired) as exc:
                raise CheckError(f"{range_name}: did not render the requested API trend") from exc
            result = read(predicate)
            if not isinstance(result, dict) or "dates" not in result:
                if result is None:
                    report_client_mismatch(read)
                reason = (result or {}).get("failure", "did not render the requested API trend")
                raise CheckError(f"{range_name}: {reason}")
            return result

        try:
            command("get", "url")
        finally:
            # Even an interrupted startup can leave the first of the two processes.
            capture_error = False
            for path in (browser_pid, pid_file):
                try:
                    pid = int(path.read_text().strip())
                    identity = process_identity(pid) if pid > 1 else None
                    if not identity:
                        raise ValueError("missing process identity")
                    owned.append((pid, identity))
                except (OSError, ValueError, subprocess.SubprocessError):
                    capture_error = True
            if capture_error and sys.exc_info()[1] is None:
                raise CheckError("private browser process identity unavailable")
        # A static asset runs no dashboard bootstrap. Require the init script
        # on a clean navigation before giving this browser any live page.
        command("open", url + "/web/quota.js")
        if read("window.releaseReadGuard?.()") is not True:
            raise CheckError("dashboard read guard unavailable")
        command("open", url + "/?range=7d")
        if quota:
            return quota_check(command, read, started + 120, renderer)
        observe("7d")
        ranges = {}
        for selected in ("30d", "7d"):
            read("window.releaseOverview.reset(); true")
            first_day = datetime.now(BUCKET_ZONE).date()
            command("select", "#range", selected)
            if not read("document.querySelector('#daily-cost-data').open"):
                # A range change hides the old table until the new statistics arrive.
                observe(selected)
                command("scrollintoview", "#daily-cost-data summary")
                command("click", "#daily-cost-data summary")
            observed = observe(selected, visible=True)
            ranges[selected] = report_range(selected, observed, first_day, datetime.now(BUCKET_ZONE).date())
        return {"status": "passed", "ranges": ranges}
    finally:
        errors = []
        if pid_file.exists():
            try:
                subprocess.run(cli + ["close"], env=env, cwd=root, stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=8, check=True)
            except (subprocess.SubprocessError, OSError):
                errors.append("private browser session close failed")
        for pid, identity in owned:
            try:
                reap_owned(pid, identity)
            except (CheckError, subprocess.SubprocessError, OSError):
                errors.append("private process cleanup unverified")
        if errors:
            primary = sys.exc_info()[1]
            reason = str(primary) if isinstance(primary, CheckError) else "overview verification"
            raise CheckError("; ".join([reason, *errors]))



def cancel(_signum, _frame):
    raise CheckError("verification cancelled")


def _instant(value):
    if value is None:
        return None
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("missing time zone")
    return stamp


def snapshot_report(url, data, baseline=None):
    """Keep one row per configured machine, including those without quota accounts."""
    rows = data["machines"]
    owners = [m["name"] for m in rows if m["this_machine"] is True]
    if (len(owners) != 1 or len(rows) != data["coverage"]["declared"]
            or sum(m["admitted"] is True for m in rows) != data["coverage"]["admitted"]):
        raise CheckError("Incomplete machine list. Check the Hub and its selected configuration.")
    owner = owners[0]
    previous = {}
    if baseline is not None:
        previous = baseline["machines"]
        if (baseline["url"] != url or baseline["collector"] != owner or not isinstance(previous, dict)
                or owner not in previous or len(previous) != baseline["declared"]):
            raise CheckError("Use a baseline from this dashboard and collecting machine.")
    machines = {}
    for row in rows:
        name = row["name"]
        if not name or not name.isprintable() or name in machines:
            raise CheckError("Cannot identify every machine. Check the Hub configuration.")
        # The worker can publish another copy of an unchanged observation.
        # Never substitute the time of publication for the source reading.
        times = {"contact": row["last_successful_contact_ts"], "published": row["last_sync_ts"],
                 "observed": (row.get("statistics") or {}).get("observed_at")}
        issues = []
        if data["terminal"] is not True:
            issues.append("round in progress")
        if (row["last_attempt_outcome"] != "success" or row["availability"] != "reachable"
                or _instant(times["contact"]) != _instant(row["last_attempt_ts"])):
            issues.append("last contact not confirmed")
        if row["admitted"] is not True:
            issues.append("snapshot excluded")
        if row["stale"] is not False:
            issues.append("snapshot not current")
        if baseline is not None and name not in previous:
            issues.append("new machine without baseline")
        for field, value in times.items():
            at = _instant(value)
            before = _instant(previous[name][field]) if name in previous else None
            if at is None:
                issues.append(field + " time missing")
            elif name in previous and before is None:
                issues.append(field + " baseline missing")
            elif before is not None and at <= before:
                issues.append(field + " time did not advance")
        machines[name] = {**times, "issues": issues}
    missing = sorted(set(previous) - set(machines))
    status = "passed" if baseline is not None else "observed"
    if missing or any(m["issues"] for m in machines.values()):
        status = "unverified"
    return dict(status=status, url=url, collector=owner, declared=len(rows), machines=machines, missing=missing)


def check_snapshots(url, path):
    target = urlsplit(url)
    conn = HTTPConnection(target.hostname, target.port, timeout=15)
    try:
        before = json.loads(path.read_text()) if path else None
        if path and not isinstance(before, dict):
            raise CheckError("Supply a saved --sync report as the baseline.")
        conn.request("GET", "/api/sync-status", headers={"Origin": url})
        response = conn.getresponse()
        if response.status != 200:
            raise CheckError("Cannot read sync status. Check the local dashboard and its Hub connection.")
        report = snapshot_report(url, json.load(response), before)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, HTTPException) as exc:
        raise CheckError("Cannot verify collection. Check the Hub response and the saved --sync report.") from exc
    finally:
        conn.close()
    print(json.dumps(report, separators=(",", ":")))
    if report["status"] == "unverified":
        print("Hub snapshot progress unverified. Check 采集与诊断 and the next scheduled round.", file=sys.stderr)
        for name, machine in report["machines"].items():
            if machine["issues"]:
                print(name, "—", ", ".join(machine["issues"]), file=sys.stderr)
        if report["missing"]:
            print("Missing machines", json.dumps(report["missing"]), file=sys.stderr)
        if any(issue.endswith(" baseline missing") for m in report["machines"].values() for issue in m["issues"]):
            print("Keep the original. Save a complete reading separately and compare the following round.",
                  file=sys.stderr)
        return 1
    if before is None:
        print("Hub snapshots observed. Compare with --baseline after the next scheduled round.", file=sys.stderr)
    else:
        print(f"Contact, publication and source times advanced on all {report['declared']} machines.", file=sys.stderr)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", type=local_origin, default="http://127.0.0.1:39001")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--quota", action="store_true",
                      help="check current machine details, history-only providers, diagnostics and account cards")
    mode.add_argument("--sync", action="store_true",
                      help="read all Hub machine timestamps once, without a browser or refresh (JSON on stdout)")
    parser.add_argument("--baseline", type=Path, help="compare --sync with an earlier JSON report from the same Hub")
    parser.add_argument("--agent-browser", help="public agent-browser executable")
    parser.add_argument("--browser", help="Chrome or Chromium executable")
    args = parser.parse_args()
    if args.baseline and not args.sync:
        parser.error("--baseline requires --sync")
    if args.sync and (args.browser or args.agent_browser):
        parser.error("--sync reads the dashboard API directly and takes no browser options")
    pinned = PROJECT / "node_modules/.bin/agent-browser"
    cli = args.agent_browser or (str(pinned) if pinned.exists() else shutil.which("agent-browser"))
    chrome = args.browser or shutil.which("chromium") or shutil.which("google-chrome")
    if not chrome and sys.platform == "darwin":
        chrome = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    try:
        signal.signal(signal.SIGTERM, cancel)
        if args.sync:
            return check_snapshots(args.url, args.baseline)
        if not cli or not chrome:
            raise CheckError("agent-browser or Chrome missing; specify --agent-browser and --browser")
        # Disposable supervisor-owned state, including a fresh profile and socket namespace.
        with tempfile.TemporaryDirectory(prefix="am-overview-") as root, tempfile.TemporaryDirectory(
                prefix="am-sock-", dir="/tmp") as sockets:
            result = run_check(args.url, cli, chrome, Path(root), Path(sockets), quota=args.quota)
        print(json.dumps(result, separators=(",", ":")))
    except (CheckError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        # Raw tool responses can contain account data. Only expose our own checks.
        reason = str(exc) if isinstance(exc, CheckError) else type(exc).__name__
        print(json.dumps({"status": "failed", "reason": reason}), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
