"""CLI adapter extracted from the public agent-monitor command."""

import os
from pathlib import Path
import sys


def _finish_timer(result):
    from agent_monitor import hub_config
    from agent_monitor.accounts.client_accounts import refresh_scheduled
    from agent_monitor.paths import PROJECT_ROOT
    from agent_monitor.snapshots import exporter, sync

    if hub_config.enabled():
        return  # Central publication and account schedules belong to collect.
    db = Path(result["db_path"])
    try:
        # The dashboard reads admitted snapshots, not the mutable local rollup.
        # Keep this timer local even when machines.json declares SSH peers.
        sync.sync_machine(
            sync.load_machine_config().self_machine,
            db_path=db,
            quota_refresh=False,
            collection_max_age=hub_config.interval(),
            export_kwargs={"rate_limits": exporter.saved_rate_limits(db),
                           "generated_at": result["last_rollup_ts"]},
        )
    except Exception as exc:
        print("agent-monitor: local rollup saved. Dashboard publication unverified "
              f"({type(exc).__name__}). Check the installed revision and local collection "
              "status before the next scheduled run.", file=sys.stderr)
        raise SystemExit(1) from None
    finally:
        # Registered accounts only, under their separate automatic grants and
        # per-account interval. No action ever follows from loading a page.
        refresh_scheduled(PROJECT_ROOT)
    from agent_monitor.runtime.account_backup import after_collection
    after_collection(PROJECT_ROOT)


def main():
    import agent_monitor.accounting.rollup as rollup

    result = rollup.run()
    print(
        "agent-monitor rollup updated: {buckets_written} project bucket(s), "
        "{usage_buckets_written} total-usage bucket(s) over {days_recomputed} days; "
        "last_rollup_ts={last_rollup_ts}".format(
            **result
        )
    )
    if result.get("sources_blocked"):
        print(
            "ATTENTION: {sources_blocked} source path(s) are blocked; project rows were preserved "
            "and new usage from those paths was not attributed to a project. The agent/model totals "
            "still include this usage. Run 'agent-monitor rollup blockers' for persistent status and "
            "available recovery guidance.".format(
                **result
            )
        )
    if os.environ.get("AGENT_MONITOR_STANDALONE_TIMER") == "1":
        _finish_timer(result)


if __name__ == "__main__":
    main()
