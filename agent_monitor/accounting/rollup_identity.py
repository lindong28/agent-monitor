#!/usr/bin/env python3
import argparse
import json
import shlex
import sys

from agent_monitor import ingestion
from agent_monitor.ingestion.project_identity import ProjectIdentityRecoveryError
from agent_monitor.ingestion.project_recovery import blocker_evidence, display_remote, reviewed_assignment


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="agent-monitor rollup",
        description=(
            "Inspect persistent project-identity blockers and explicitly pin a resolved source. "
            "Blocked paths retain archived usage; their project attribution needs recovery. "
            "Recovery preserves historical rollup rows."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    blockers = subparsers.add_parser(
        "blockers",
        help="list persistent active blockers and available recovery guidance",
    )
    blockers.add_argument('--path', help='inspect only this blocked source path')
    recover = subparsers.add_parser(
        "recover",
        help="pin a source after its current path or remote uniquely matches an existing identity",
    )
    recover.add_argument("--path", required=True, help="blocked source path")
    recover.add_argument(
        "--pin-existing",
        required=True,
        help="existing identity that must be directly and uniquely derivable from this source",
    )
    reviewed = subparsers.add_parser(
        "recover-reviewed",
        help="preview operator-reviewed project assignments; --apply writes identities only",
    )
    reviewed.add_argument("--manifest", help="reviewed version 1 assignment JSON (batch mode)")
    reviewed.add_argument('--path', help='preview one blocked source without writing a manifest')
    reviewed.add_argument('--project', help='explicitly chosen project for --path')
    reviewed.add_argument('--expected-blocker', help='binding printed by the single-path preview; required with --apply')
    reviewed.add_argument("--apply", action="store_true", help="commit the validated batch of identities")
    args = parser.parse_args(argv)

    try:
        if args.command == "blockers":
            return _print_blockers(args.path)
        if args.command == "recover-reviewed":
            return _recover_reviewed(args)
        recovered = ingestion.IDENTITY_STORE.pin(args.path, args.pin_existing)
        print(
            "RECOVERED: pinned {source_path} to directly matched identity {project}; status={status}".format(
                source_path=recovered["source_path"],
                project=args.pin_existing,
                status=recovered["status"],
            )
        )
        return 0
    except ProjectIdentityRecoveryError as exc:
        print("RECOVERY REFUSED: %s" % exc, file=sys.stderr)
        return 2


def _recover_reviewed(args):
    if args.manifest:
        if args.path or args.project or args.expected_blocker:
            raise ProjectIdentityRecoveryError('Use --manifest or --path with --project, not both.')
        try:
            with open(args.manifest, encoding="utf-8") as handle:
                manifest = json.load(handle)
        except (OSError, ValueError) as exc:
            raise ProjectIdentityRecoveryError(
                "Cannot read reviewed manifest; check --manifest JSON: %s" % exc
            ) from exc
        command = 'agent-monitor rollup recover-reviewed --manifest %s' % shlex.quote(args.manifest)
    else:
        if not args.path or not args.project:
            raise ProjectIdentityRecoveryError('Supply --path and --project, or --manifest for a reviewed batch.')
        manifest, revision = reviewed_assignment(ingestion.IDENTITY_STORE, args.path, args.project)
        if args.apply and not args.expected_blocker:
            raise ProjectIdentityRecoveryError('Preview without --apply first, then use its --expected-blocker confirmation command.')
        if args.expected_blocker and args.expected_blocker != revision:
            raise ProjectIdentityRecoveryError('Blocker or chosen project changed; preview the current assignment again.')
        command = ('agent-monitor rollup recover-reviewed --path %s --project %s --expected-blocker %s' %
                   (shlex.quote(args.path), shlex.quote(args.project), revision))
        if not args.apply:
            _print_evidence(args.path)
    assignments = ingestion.IDENTITY_STORE.recover_reviewed(manifest, apply=args.apply)
    if args.apply:
        print("RECOVERED: committed %d reviewed project identities." % len(assignments))
    else:
        print("PREVIEW: %d reviewed project assignments validated; no data changed." % len(assignments))
    print("Scope: project identities only. Raw usage and historical rollup rows are unchanged.")
    print("Later normal refresh keeps existing history protections; this does not backfill all historical project totals.")
    for item in assignments:
        print("  %s -> %s" % (item["source_path"], item["project"]))
    if not args.apply:
        print('To commit this reviewed assignment:')
        print('  %s --apply' % command)
    return 0


def _print_blockers(source_path=None):
    blockers = ingestion.IDENTITY_STORE.list_blockers(status="active")
    if source_path:
        blockers = [b for b in blockers if b['source_path'] == source_path]
        if not blockers:
            raise ProjectIdentityRecoveryError('No active blocker for %s.' % source_path)
    if not blockers:
        print("OK: no active project identity blockers.")
        return 0

    print(
        "ATTENTION: %d ACTIVE project identity blocker(s). Existing rollup rows are preserved, "
        "archived usage is retained, but project attribution for these paths is blocked." % len(blockers)
    )
    for blocker in blockers:
        candidate = display_remote(blocker["resolved_candidate"]) or "unavailable"
        path_arg = shlex.quote(blocker["source_path"])
        print("")
        print("source_path: %s" % blocker["source_path"])
        print("reason: %s" % blocker["reason"])
        print("resolved_candidate: %s" % candidate)
        print("pin_candidate: %s" % (blocker["pin_candidate"] or "unavailable"))
        print("first_seen: %s" % blocker["first_seen"])
        print("last_seen: %s" % blocker["last_seen"])
        print("status: %s" % blocker["status"])
        print("Recovery never rewrites historical rollup rows.")
        if source_path:
            _print_evidence(blocker['source_path'])
        else:
            print('Inspect retained source evidence: agent-monitor rollup blockers --path %s' % path_arg)
        if blocker["pin_candidate"]:
            print("Available recovery command:")
            pin_target = shlex.quote(blocker["pin_candidate"])
            print("  agent-monitor rollup recover --path %s --pin-existing %s" % (path_arg, pin_target))
        else:
            print("Automatic pinning is not possible; this blocker needs an explicitly reviewed assignment manifest.")
            print("Preview it with: agent-monitor rollup recover-reviewed --manifest <reviewed.json>")
            print('Or preview one explicit choice without a manifest:')
            print('  agent-monitor rollup recover-reviewed --path %s --project <chosen-project>' % path_arg)
            print("Migrating historical project keys is not supported by this tooling.")
    return 1


def _print_evidence(source_path):
    evidence = blocker_evidence(ingestion.IDENTITY_STORE, source_path)
    print('Current repository origin: %s' % (evidence['current_remote'] or 'unavailable (source missing or no readable origin)'))
    usage = evidence['usage']
    if usage is None:
        print('Retained usage: unavailable; inspect the original machine archive before choosing an identity.')
    else:
        print('Retained usage: %d entries; %s tokens; %s to %s (source timestamps).' %
              (usage['entries'], usage['tokens'] if usage['tokens'] is not None else 0,
               usage['start'] or 'none', usage['end'] or 'none'))
        amount = 'unknown' if usage['known_cost'] is None else '$%.6f' % usage['known_cost']
        print('Retained known-cost subtotal: %s; %d priced, %d unpriced. Estimates are not invoices.' %
              (amount, usage['priced'], usage['entries'] - usage['priced']))
        print('Archive authority begins: %s; this does not establish a project assignment.' % (evidence['authority'] or 'unknown'))
    if not evidence['source_evidence_available']:
        print('Recorded repository origins: unavailable (no retained source index).')
    else:
        if not evidence['origins'] and not evidence['source_unavailable']:
            print('No matching retained source paths; historical repository origin is unknown.')
        for remote, count in evidence['origins'].items():
            print('Recorded repository origin: %s (%d source header(s)).' % (remote, count))
        if evidence['source_unavailable']:
            print('%d source header(s) unavailable, moved, or missing matching repository metadata.' % evidence['source_unavailable'])
        if evidence['source_omitted']:
            print('Source header inspection limited to 128 files; additional sources remain unverified.')
        if len(evidence['origins']) > 1:
            print('Multiple recorded repository origins: choose one work-project identity explicitly; this recovery does not split sessions.')
    print('Amounts and the current origin do not prove an earlier project identity. Existing unrelated legacy history remains protected.')


if __name__ == "__main__":
    raise SystemExit(main())
