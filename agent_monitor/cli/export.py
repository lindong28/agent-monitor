"""CLI adapter extracted from the public agent-monitor command."""


OFFER_ENV = "AGENT_MONITOR_PUBLIC_PRICING_OFFERED_AT"
QUOTA_COVERAGE_ENV = "AGENT_MONITOR_ACCOUNT_QUOTA_COVERAGE"
BUSY_EXIT = 75
BUSY_RESPONSE = "AGENT_MONITOR_ROLLUP_BUSY"
SCHEDULED_ENV = "AGENT_MONITOR_COLLECTION_MAX_AGE_SECONDS"


def main():
    import argparse
    import json
    import os
    import sys

    import agent_monitor.snapshots.exporter as exporter

    parser = argparse.ArgumentParser(prog="agent-monitor export")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--out", help="create an export bundle directory")
    mode.add_argument("--receive-pricing", nargs=2, help=argparse.SUPPRESS)
    mode.add_argument("--quota-only", action="store_true", help="refresh quota without exporting statistics")
    mode.add_argument(
        "--version",
        action="store_true",
        help="print the exporter commit without reading or refreshing rollup state",
    )
    cache = parser.add_mutually_exclusive_group()
    cache.add_argument("--cached-state", action="store_true", help="export saved statistics and quota only; do not read provider sources or refresh state")
    cache.add_argument("--cached-quota", action="store_true", help="collect statistics without actively querying provider Quota")
    parser.add_argument("--automatic-quota", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--gui-quota", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--quota-exclusions", help=argparse.SUPPRESS)
    from agent_monitor.storage import RollupLockTimeout
    args = parser.parse_args()
    if args.cached_state and (not args.out or args.automatic_quota or args.gui_quota or args.quota_exclusions is not None):
        parser.error("--cached-state requires --out and cannot use quota refresh options")

    try:
        if args.receive_pricing:
            from agent_monitor import hub_config
            from agent_monitor.accounting import public_pricing
            from agent_monitor.snapshots import generation
            stamp, expected_identity = args.receive_pricing
            if (hub_config.enabled() and not hub_config.is_hub()
                    and expected_identity == generation.self_certified_host_identity()):
                public_pricing.receive(sys.stdin, float(stamp))
        elif args.version:
            print(exporter.exporter_version())
        elif args.quota_only:
            exclusions = json.loads(args.quota_exclusions) if args.quota_exclusions else None
            from agent_monitor.quota.quota_recovery import validate_exclusions
            validate_exclusions(exclusions or {})
            print(json.dumps(exporter.export_quota(gui_quota=args.gui_quota, blocked_accounts=exclusions, **({"automatic_quota": True} if args.automatic_quota else {})), sort_keys=True))
        elif args.cached_state:
            manifest = exporter.export_cached_bundle(output_path=args.out)
            print(json.dumps(manifest, sort_keys=True))
        else:
            if QUOTA_COVERAGE_ENV in os.environ:
                from agent_monitor.quota import quota_coordination
                quota_coordination.receive(os.environ[QUOTA_COVERAGE_ENV])
            manifest = exporter.export_bundle(output_path=args.out, quota_refresh=not args.cached_quota, gui_quota=args.gui_quota,
                                              **({"automatic_quota": True} if args.automatic_quota else {}),
                                              **({"collection_max_age": int(os.environ[SCHEDULED_ENV])}
                                                 if SCHEDULED_ENV in os.environ else {}))
            print(json.dumps(manifest, sort_keys=True))
            offered_at = os.environ.get(OFFER_ENV)
            if offered_at:
                from agent_monitor import hub_config
                from agent_monitor.accounting import public_pricing
                try:
                    if hub_config.enabled() and not hub_config.is_hub() and public_pricing.needs_offer(float(offered_at)):
                        print(public_pricing.NEEDED, file=sys.stderr)
                except (OSError, ValueError, TypeError):
                    pass  # An unusable hint cannot invalidate a completed export.
    except RollupLockTimeout:
        if SCHEDULED_ENV not in os.environ:
            raise
        print(BUSY_RESPONSE, file=sys.stderr)
        raise SystemExit(BUSY_EXIT)
    except exporter.ExportError as exc:
        print("Export refused: %s" % exc, file=sys.stderr)
        raise SystemExit(2)


if __name__ == "__main__":
    main()
