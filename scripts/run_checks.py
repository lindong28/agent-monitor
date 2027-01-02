"""Run the existing development checks against this checkout with synthetic sources."""
import argparse
import json
import os
from pathlib import Path
import pwd
import socket
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
QUOTA_TESTS = (
    "test_quota_explorer",
    "test_hub.HubTests.test_scheduled_quota_becomes_due_during_rollup",
    "test_hub.HubTests.test_only_the_loaded_collection_timer_can_recheck",
    "test_hub.HubTests.test_manual_quota_request_during_directory_backup",
    "test_quota_current_state",
    "test_quota_account_scope.ScopedReauthorizationTests.test_settled_shared_incident_status_and_operator_permission",
    "test_independent_quota",
    "test_automatic_egress",
    "test_egress_recheck",
    "test_quota_refresh.ProviderTests.test_recovery_rechecks_disabled_at_rpc",
    "test_quota_refresh.ProviderTests.test_recovery_rechecks_disabled_before_save",
    "test_quota_refresh.ProviderTests.test_recovery_rechecks_disabled_after_save",
    "test_quota_refresh.ProviderTests.test_recovery_keeps_pause_until_cache_saved_and_reads_only_codex",
    "test_quota_refresh.ProviderTests.test_recovery_mismatch_failure_and_cache_failure_keep_pause",
    "test_quota_refresh.ProviderTests.test_bridge_denial_after_child_is_skip_not_provider_pause",
    "test_quota_refresh.ProviderTests.test_batch_revocation_does_not_erase_completed_provider_result",
    "test_quota_refresh.ProviderTests.test_batch_denial_keeps_identity_parse_and_unknown_failures",
    "test_quota_refresh.ProviderTests.test_account_operation_keeps_the_newer_codex_check_on_both_rows",
    "test_quota_refresh.ProviderTests.test_codex_direct_writes_separate_usage_from_check_and_keep_current_limits",
    "test_quota_applicability.QuotaApplicabilityTests.test_observed_overview_and_collection_apply_newer_confirmation_without_persisting",
    "test_overview_api_shape.OverviewApiShapeTests.test_observed_route_uses_the_admitted_snapshot_without_collection_or_memory_writes",
    "test_codex_account_http.AccountHttpTests.test_observed_cards_use_current_membership_without_materializing_or_reconciling",
    "test_client_accounts.ManagedAccounts.test_observed_accounts_read_saved_profiles_without_reconciliation",
    "test_hub_actions.HubActionsTests.test_observed_client_accounts_preserve_owner_and_permissions",
    "test_overview_release.ReaderTests",
    "test_verify_quota_updates",
    "test_account_egress",
    "test_account_egress_copy",
    "test_web_modules",
    "test_recovery_guidance_web",
    "test_recovery_network_context",
    "test_quota_auth_recovery.RecoveryApprovalTests",
    "test_quota_auth_recovery.ReauthorizationTests.test_managed_renewal_cannot_replace_an_already_updated_login",
    "test_quota_auth_recovery.ReauthorizationTests.test_replacement_hold_checks_the_original_event_before_reauthorization",
    "test_quota_auth_recovery.ReauthorizationTests.test_interrupted_device_poll_reauthorizes_only_after_matching_shared_ack",
    "test_quota_auth_recovery.ReauthorizationTests.test_saved_same_identity_credential_restores_interrupted_task_without_device_code",
    "test_quota_auth_recovery.ReauthorizationTests.test_first_reauthorization_rejected_before_start_retains_original_task",
    "test_quota_auth_recovery.ReauthorizationTests.test_saved_login_local_commit_resumes_without_repeating_provider_work",
    "test_quota_recovery_flow.RecoveryHttpTests",
    "test_quota_rpc_evidence.RpcEvidenceTests",
    "test_quota_503.RecheckTests",
    "test_quota_503.TransportRecheckTests",
    "test_managed_codex_profiles.ManagedCodexTests.test_independent_native_grant_and_scheduled_refusal",
    "test_quota_auth_recovery.ExistingSourceRecoveryTests.test_native_hold_round_trip_keeps_original_member_location_and_receipt",
    "test_quota_auth_recovery.ExistingSourceRecoveryTests.test_shared_recovery_report_reads_the_triggering_profile_after_release",
    "test_recovery_status.RecoveryStatusTests.test_incident_read_does_not_settle_an_interrupted_admission_on_owner_or_client",
    "test_web_static.WebStaticTests.test_codex_latest_plan_replaces_old_login_plan",
    "test_web_static.SignedOutMachinesReadAsStateNotFailureTests",
)
QUOTA_BROWSER = (
    ("--quota-comparison-only", "balance and reset sorting"),
    ("--automatic-egress-only", "normal waits, early rechecks, mixed sources and diagnostic handoff"),
    ("--peer-coverage-only", "current and expired peer coverage"),
    ("--quota-actions-only", "access restrictions on the overview and account page"),
    ("--recovery-network-only", "managed recovery after a changed route through the client and Hub"),
)


def test_environment(home):
    # Capture both the login home and caller overrides before changing discovery.
    homes = {Path.home(), Path(pwd.getpwuid(os.getuid()).pw_dir)}
    protected = {base / part for base in homes for part in (
        ".codex", ".claude", ".claude.json", ".config/claude", ".local/share/codex-accounts",
        ".grok", ".kimi-code", ".gemini/antigravity-cli")}
    for key in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "CLAUDE_SECURESTORAGE_CONFIG_DIR",
                "GROK_HOME", "KIMI_CODE_HOME"):
        if os.environ.get(key):
            protected.add(Path(os.environ[key]))
    # OAuth accepts one literal directory. The parser also accepts a list.
    protected.update(Path(raw.strip()) for raw in os.environ.get("CLAUDE_CONFIG_DIR", "").split(",")
                     if raw.strip())
    roots = {str(path) for p in protected for path in (p.absolute(), p.resolve())}
    env = {key: os.environ[key] for key in (
        "LANG", "LC_ALL", "TMPDIR", "CHROME_DEVEL_SANDBOX", "LD_LIBRARY_PATH",
        "AGENT_MONITOR_KEEP_TEST_ARTIFACTS", "ARCHIVE_TEST_ROOT") if key in os.environ}
    env.update(
        HOME=str(home), CLAUDE_CONFIG_DIR=str(home / ".claude"), CODEX_HOME=str(home / ".codex"),
        GROK_HOME=str(home / ".grok"), KIMI_CODE_HOME=str(home / ".kimi-code"),
        XDG_CONFIG_HOME=str(home / ".config"), XDG_DATA_HOME=str(home / ".local/share"),
        PATH=os.pathsep.join((str(Path(sys.executable).parent), os.environ.get("PATH", os.defpath))),
        PYTHONPATH=str(ROOT / "tests/fixtures/checks"),
        PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1",
        AGENT_MONITOR_PYTHON=sys.executable,
        AGENT_MONITOR_TEST_ARTIFACTS=os.environ.get(
            "AGENT_MONITOR_TEST_ARTIFACTS", str(Path.home() / "task-artifacts/agent-monitor-tests")),
        AGENT_MONITOR_TEST_PROTECTED=json.dumps(sorted(roots)),
    )
    return env


def preflight(env, *, full=False):
    if Path.cwd() != ROOT:
        raise ValueError(f"Run from the checkout containing this script ({ROOT})")
    if sys.version_info < (3, 10):
        raise ValueError("Use the project Python (3.10+) as described in CONTRIBUTING.md")
    if os.environ.get("AGENT_MONITOR_PYTHON", sys.executable) != sys.executable:
        raise ValueError("AGENT_MONITOR_PYTHON differs from the test Python. Unset it or run this script with it.")
    if (ROOT / "state").is_symlink():
        raise ValueError("This checkout links to external state. Use a separate development checkout.")
    if full:
        # Match test_process_capabilities, including the temporary directory suffix.
        env["TMPDIR"] = tempfile.gettempdir()
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_UNIX) as probe:
            try:
                probe.bind(str(Path(directory) / "controller.sock"))
            except OSError as error:
                raise ValueError(f"Cannot bind controller.sock ({error}). Check TMPDIR or use a shorter path.") from error
    print(f"Checking {ROOT} with Python {sys.version.split()[0]} ({sys.executable})", flush=True)
    node = subprocess.check_output(["node", "--version"], env=env, text=True).strip()
    for label, command, module in (
        ("Python", [sys.executable, "-c", "import agent_monitor, tests, requests, socks, colorama"], "tests"),
        ("CLI", ["./agent-monitor", "bundle-read", "--help"], "agent_monitor.cli"),
    ):
        report = Path(env["HOME"]) / f"{label}.json"
        subprocess.run(command, env=dict(env, AGENT_MONITOR_TEST_PROBE=str(report)),
                       check=True, stdout=subprocess.DEVNULL)
        if not report.exists():
            raise ValueError(f"{label} did not load the test guard. Check the launcher and PYTHONPATH.")
        actual = json.loads(report.read_text())
        if (actual["python"], actual["prefix"]) != (sys.executable, sys.prefix):
            raise ValueError(f"{label} used another interpreter or virtual environment ({actual['python']})")
        for name in ("agent_monitor", module):
            if actual["modules"].get(name) != str(ROOT.joinpath(*name.split("."), "__init__.py")):
                raise ValueError(f"{label} did not import {name} from this checkout")
        if (actual["home"], actual["codex"], actual["claude"]) != (
                env["HOME"], env["CODEX_HOME"], env["CLAUDE_CONFIG_DIR"]):
            raise ValueError(f"{label} did not use the isolated test home and source paths")
    print(f"Preflight passed. Node {node}, Python and CLI checked. Test home {env['HOME']}", flush=True)


def run(args, env):
    quota = args.task == "quota"
    if quota:
        print("Quota comparison: sorting, waits, skips, mixed sources, access, late readings and overdue checks.",
              flush=True)
        env["PYTHONPATH"] += os.pathsep + str(ROOT / "tests")
    selection = QUOTA_TESTS if quota else ("discover", "-s", "tests")
    stages = [("quota tests" if quota else "full suite", [sys.executable, "-m", "unittest", *selection])]
    if args.browser:
        base = ["node", "scripts/accept_device_connection.mjs", "--python", sys.executable,
                "--browser", args.browser]
        if args.vendor:
            base += ["--vendor", args.vendor]
        if args.agent_browser:
            base += ["--agent-browser", args.agent_browser]
        for flag, title in QUOTA_BROWSER:
            stages.append((f"{title} ({flag})", [*base, flag]))
    failed = []
    for title, command in stages:
        print(f"Running {title}", flush=True)
        try:
            subprocess.run(command, env=env, check=True)
        except (OSError, subprocess.CalledProcessError) as error:
            reason = f"exit {error.returncode}" if isinstance(error, subprocess.CalledProcessError) else str(error)
            print(f"Failed {title}: {reason}", file=sys.stderr)
            failed.append(title)
        else:
            print(f"Passed {title}", flush=True)
    if not args.browser:
        print("Browser acceptance was not run. Use quota --browser /absolute/path/to/Chrome for the dashboard.")
    if failed:
        print(f"Failed checks: {', '.join(failed)}. See the errors above.", file=sys.stderr)
        return 1
    print(f"Passed {args.task} checks ({'including dashboard' if args.browser else 'Python and Node only'}).")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", choices=("preflight", "full", "quota"),
                        help="check the environment, run unittest discovery or check quota comparison and notices")
    parser.add_argument("--browser", help="also run the quota dashboard scenarios with this Chrome executable")
    parser.add_argument("--vendor", help="installed web/vendor directory for browser acceptance")
    parser.add_argument("--agent-browser", help="alternate absolute path to the public agent-browser CLI")
    args = parser.parse_args()
    if args.browser and args.task != "quota" or (args.vendor or args.agent_browser) and not args.browser:
        parser.error("browser options require quota --browser /absolute/path/to/Chrome")
    with tempfile.TemporaryDirectory(prefix="monitor-check-") as directory:
        env = test_environment(Path(directory).resolve())
        try:
            preflight(env, full=args.task == "full")
        except (ValueError, OSError, subprocess.CalledProcessError) as error:
            print(f"Preflight failed. No tests started. {error}", file=sys.stderr)
            return 1
        return 0 if args.task == "preflight" else run(args, env)


if __name__ == "__main__":
    sys.exit(main())
