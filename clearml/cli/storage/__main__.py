"""clearml-storage: report, publish and clean up ClearML Metrics and artifact storage usage."""

import argparse
import fnmatch
import json
import sys
from datetime import datetime, timezone
from typing import List, Optional

import attr
import requests

from clearml.backend_api import Session
from clearml.cli.storage.cleanup import (
    ACTIONS,
    MERGE_NOTE,
    Filters,
    GuardError,
    Plan,
    RemovalLog,
    check_guards,
    execute,
    select,
)
from clearml.cli.storage.client import ApiError, Client, WriteClient
from clearml.cli.storage.estimate import Estimator
from clearml.cli.storage.guard import ScopeError, assert_live_in_scope, assert_plan_in_scope, is_local, under
from clearml.cli.storage.inventory import Inventory
from clearml.cli.storage.publish import DEFAULT_PROJECT, property_plan, publish, write_properties
from clearml.cli.storage.report import DIMENSIONS, build_report, render_table
from clearml.cli.storage.residual import render_residual, residual
from clearml.cli.storage.units import UNIT_NOTE, human, parse_size
from clearml.version import __version__


Session.add_client("clearml-storage", __version__)

FILTER_FLAGS = ("project", "older_than", "archived", "kind", "hidden", "min_size", "action", "keep_last_days")


def _sampling(p: argparse.ArgumentParser) -> None:
    p.add_argument("--sample-events", type=int, default=20, help="events sampled per (entity, type) for size")
    p.add_argument("--sample-files", type=int, default=5, help="debug sample files sized per entity")
    p.add_argument("--no-calibration", action="store_true", help="report raw wire bytes, skip the per-type calibration")
    p.add_argument("--workers", type=int, default=8)
    p.add_argument("--timeout", type=float, default=60, help="read timeout in seconds per API request (default 60)")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="clearml-storage", description=__doc__)
    sub = p.add_subparsers(dest="cmd")
    sub.required = True  # add_subparsers(required=...) needs Python 3.7
    sub.add_parser("whoami", help="show which workspace the credentials resolve to")

    r = sub.add_parser("report", help="inventory, estimate and report (read-only)")
    r.add_argument("--format", choices=("table", "json"), default="table")
    r.add_argument("--output", help="write to this file instead of stdout")
    r.add_argument("--group-by", action="append", choices=DIMENSIONS, help="repeatable; default: all dimensions")
    r.add_argument("--top", type=int, default=10, help="rows per table section")
    r.add_argument("--limit", type=int, help="measure only the N most recently updated tasks/models (quick run)")
    r.add_argument(
        "--billed", type=parse_size, help="billed Metrics figure, e.g. 42GB (decimal), 42GiB (binary) or bytes"
    )
    r.add_argument("--include-shared", action="store_true", help="include public example entities of other companies")
    r.add_argument("--project", help="measure only items whose project path matches this glob (saves API calls)")
    r.add_argument(
        "--only-under",
        help="scope for writes: required for --publish and --write-properties on non-local servers; every write "
        "stays inside this project and its sub-projects",
    )
    r.add_argument("--publish", action="store_true", help="write the report into ClearML as a 'Storage usage' task")
    r.add_argument("--publish-project", default=DEFAULT_PROJECT, help="project for the Storage usage task")
    r.add_argument("--write-properties", action="store_true", help="opt in: write per-task size user properties")
    r.add_argument(
        "--yes", action="store_true", help="really write properties (without it --write-properties only counts)"
    )
    _sampling(r)

    c = sub.add_parser(
        "cleanup",
        help="dry run by default: writes a plan. --execute --plan <file> acts only on the plan's ids",
    )
    c.add_argument("--action", choices=ACTIONS, help="delete (tasks and their files) or trim-logs; default delete")
    c.add_argument("--project", help="glob on the project path, e.g. 'su-test/*'")
    c.add_argument("--older-than", type=float, help="last update older than this many days")
    c.add_argument("--archived", choices=("yes", "no", "any"), help="default yes: only archived items")
    c.add_argument("--kind", action="append", choices=("task", "dataset", "report"), help="repeatable; default task")
    c.add_argument("--hidden", choices=("yes", "no", "any"), help="default any")
    c.add_argument("--min-size", type=parse_size, help="minimum estimated bytes (delete: metrics+storage; trim: logs)")
    c.add_argument("--keep-last-days", type=float, help="trim-logs only: keep log records newer than this; default 0")
    c.add_argument("--plan-out", help="where the dry run writes the plan (default cleanup-plan-<timestamp>.json)")
    c.add_argument(
        "--only-under",
        help="scope for --execute: required on non-local servers; aborts unless every planned task is in this "
        "project tree",
    )
    c.add_argument("--execute", action="store_true", help="execute --plan; no filters are evaluated")
    c.add_argument("--plan", help="plan file to execute")
    c.add_argument("--workspace", help="workspace name; must equal the one the credentials resolve to")
    c.add_argument("--allow-published", action="store_true", help="allow deleting published tasks")
    c.add_argument("--log", help="removal log path (default cleanup-log-<timestamp>.jsonl)")
    _sampling(c)
    return p


def _estimate(
    client: Client, who: dict, args, include_shared: bool = False, limit: Optional[int] = None, with_outputs=False
):
    inv = Inventory(client, who["company_id"], include_shared)
    pattern = getattr(args, "project_filter", None)
    if pattern:
        everything, inv.items = inv.items, [i for i in inv.items if fnmatch.fnmatch(i.project, pattern)]
        if with_outputs:  # cleanup deletes a task's output models with it, so they must be measured too
            kept = {i.id for i in inv.items}
            outputs = {m for t, models in inv.output_models.items() if t in kept for m in models}
            inv.items += [i for i in everything if i.kind == "model" and i.id in outputs and i.id not in kept]
    est = Estimator(client, args.sample_events, args.sample_files, args.workers, not args.no_calibration)
    items, usages = est.run(inv, limit)
    return inv, est, items, usages


def _require_scope(client: Client, what: str, only_under: Optional[str]) -> Optional[str]:
    """Writes on a non-local server need --only-under. Returns an error message or None."""
    if not is_local(client.host) and not only_under:
        return f"refused: {what} on a non-local server ({client.host}) needs --only-under <project>"
    return None


def run_report(client: Client, who: dict, args) -> int:
    writes = args.publish or args.write_properties
    if writes:
        err = _require_scope(client, "--publish/--write-properties", args.only_under)
        if err is None and not is_local(client.host):
            if args.include_shared:
                err = "refused: --include-shared with writes on a non-local server"
            elif args.write_properties and not args.project:
                err = "refused: --write-properties on a non-local server needs --project (the filter) as well"
            elif args.publish and not under(args.publish_project, args.only_under):
                err = f"refused: --publish-project {args.publish_project!r} is not under {args.only_under!r}"
        if err:
            print(err, file=sys.stderr)
            return 2
    args.project_filter = args.project
    inv, est, items, usages = _estimate(client, who, args, args.include_shared, args.limit)
    meta = {
        "generated": datetime.now(timezone.utc).isoformat(),
        "workspace": who,
        "counts": inv.counts(),
        "counts_total_items": len(inv.items),
        "measured_items": len(items),
        "limited": len(items) + len(est.unmeasured) < len(inv.items),
        "unmeasured": [
            {"id": i.id, "name": i.name, "project": i.project, "reason": est.unmeasured[i.id]}
            for i in inv.items
            if i.id in est.unmeasured
        ],
        "unreachable_hosts": [
            {"host": h, "reason": est._dead.get(h, ""), "files_skipped": n} for h, n in sorted(est.skipped.items())
        ],
        "shared_excluded": inv.shared_excluded,
        "method": est.method,
        "project_filter": args.project,
    }
    rep = build_report(meta, items, usages)
    if args.billed is not None:
        rep["residual"] = residual(args.billed, items, usages, meta)
    if args.format == "json":
        out = json.dumps(rep, indent=2)
    else:
        out = render_table(rep, args.top, tuple(args.group_by or DIMENSIONS))
        out += f"\n\nSizes: {UNIT_NOTE}"
        if "residual" in rep:
            out += render_residual(rep["residual"])
    if args.output:
        with open(args.output, "w") as f:
            f.write(out + "\n")
    else:
        print(out)
    if meta["unmeasured"]:
        print(
            f"{len(meta['unmeasured'])} items could not be measured (see meta.unmeasured in --format json)",
            file=sys.stderr,
        )
    if args.publish or args.write_properties:
        if meta["limited"] or meta["unmeasured"]:
            print(
                "--publish and --write-properties need a complete run (no --limit, no unmeasured items)",
                file=sys.stderr,
            )
            return 2
    print(f"API calls: {client.api_calls}", file=sys.stderr)
    if args.publish:
        res = publish(client, rep, items, usages, Session.get_app_server_host(), args.publish_project)
        print(f"published run {res['run']} to project {res['project']!r}: {res['url']}", file=sys.stderr)
    if args.write_properties:
        plan = property_plan(items, usages)
        allowed = None
        if args.only_under:
            names = {i.id: i.project for i in items}
            try:
                print(assert_plan_in_scope([(t, names[t]) for t in plan], args.only_under))
                if args.yes:
                    print(assert_live_in_scope(client, list(plan), args.only_under))
            except ScopeError as ex:
                print(f"refused: {ex}", file=sys.stderr)
                return 2
            allowed = set(plan)
        if not args.yes:
            print(
                f"--write-properties would write {len(plan)} tasks' mb_*/file_count/updated user properties; "
                "add --yes to do it "
                "(this edits each task and moves its last_change, so earlier cleanup plans will skip them)",
                file=sys.stderr,
            )
        else:
            print(
                "properties: "
                + str(write_properties(WriteClient(allowed_ids=allowed, timeout=getattr(args, "timeout", None)), plan, args.workers)),
                file=sys.stderr,
            )
    return 0


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def run_cleanup(client: Client, who: dict, args) -> int:
    if args.execute:
        if not is_local(client.host):
            if args.allow_published:
                print("refused: --allow-published on a non-local server", file=sys.stderr)
                return 2
            err = _require_scope(client, "cleanup --execute", args.only_under)
            if err:
                print(err, file=sys.stderr)
                return 2
        given = [f for f in FILTER_FLAGS if getattr(args, f) is not None]
        if given or not args.plan:
            print(
                "--execute needs --plan <file> and takes no filters; the plan alone decides what is removed",
                file=sys.stderr,
            )
            return 2
        try:
            plan = Plan.load(args.plan)
            check_guards(plan, who, args.workspace)
        except GuardError as ex:
            print(f"refused: {ex}", file=sys.stderr)
            return 2
        allowed = None
        if args.only_under:
            try:
                print(assert_plan_in_scope([(i.id, i.project) for i in plan.items], args.only_under))
                print(assert_live_in_scope(client, [i.id for i in plan.items], args.only_under))
            except ScopeError as ex:
                print(f"refused: {ex}; nothing executed", file=sys.stderr)
                return 2
            allowed = {i.id for i in plan.items}
        try:
            log = RemovalLog(args.log or f"cleanup-log-{_stamp()}.jsonl")
        except FileExistsError as ex:
            print(f"refused: removal log already exists: {ex.filename}", file=sys.stderr)
            return 2
        try:
            summary = execute(
                plan,
                client,
                WriteClient(allowed_ids=allowed, timeout=getattr(args, "timeout", None)),
                log,
                args.allow_published,
            )
        finally:
            log.close()
        print(f"executed {len(plan.items)} planned items: {summary['outcomes']}")
        print(f"removal log: {log.path}")
        print(summary["note"])
        if "not started" in summary["outcomes"]:
            print(
                "interrupted: the item in progress was finished; run the same plan again with a new --log to continue "
                "(items already removed are skipped as already gone)",
                file=sys.stderr,
            )
            return 130
        return 0

    if args.only_under:
        print("--only-under is only used with --execute", file=sys.stderr)
        return 2
    if args.plan or args.workspace or args.allow_published:
        print("--plan, --workspace and --allow-published are only used with --execute", file=sys.stderr)
        return 2
    action = args.action or "delete"
    filters = Filters(
        project=args.project,
        older_than_days=args.older_than,
        archived=args.archived or "yes",
        kinds=tuple(args.kind or ["task"]),
        hidden=args.hidden or "any",
        min_bytes=args.min_size or 0,
    )
    args.project_filter = args.project  # measure only what the filter can select, not the whole workspace
    inv, est, items, usages = _estimate(client, who, args, with_outputs=True)
    if est.unmeasured:
        print(f"warning: {len(est.unmeasured)} items could not be measured and are not in this plan", file=sys.stderr)
    chosen = select(items, usages, filters, action, output_models=inv.output_models)
    keep = round((args.keep_last_days or 0) * 86400)
    plan = Plan(
        {k: who[k] for k in ("api_server", "workspace", "company_id", "user")}, action, vars_of(filters), keep, chosen
    )
    path = args.plan_out or f"cleanup-plan-{_stamp()}.json"
    plan.dump(path)
    print(f"DRY RUN: action={action} filters={vars_of(filters)}")
    for i in chosen:
        pub = " PUBLISHED" if i.status == "published" else ""
        print(f"  {i.id[:8]}  {human(i.est_bytes):>10}  {i.kind:<7} {i.project} / {i.name}{pub}")
    print(f"{len(chosen)} items, estimated {human(plan.total_bytes)} ({UNIT_NOTE})")
    floors = sum(u.lower_bound for u in usages if u.item_id in {i.id for i in chosen})
    if floors:
        print(f"note: {floors} event counts hit a server limit, so the estimate above is at least that much")
    print(f"plan written to {path}")
    print(f"execute with: clearml-storage cleanup --execute --plan {path} --workspace {who['workspace']!r}")
    print(MERGE_NOTE)
    return 0


def vars_of(f: Filters) -> dict:
    return {**attr.asdict(f), "kinds": list(f.kinds)}


def cli(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        client = Client(timeout=getattr(args, "timeout", None))
        who = client.whoami()
        return _dispatch(args, client, who)
    except (ApiError, requests.exceptions.RequestException) as ex:
        print(f"error: {ex}", file=sys.stderr)
        return 1


def _dispatch(args, client: Client, who: dict) -> int:
    src = who["config_source"]
    print(
        f"workspace: {who['workspace']} | tier: {who['tier']} | user: {who['user']} | "
        f"api: {who['api_server']} | config: {src['config_file']} env: {src['env_overrides_set']}",
        file=sys.stderr,
    )
    if "home_workspace" in who:
        h = who["home_workspace"]
        print(f"(home workspace of this user, not in use: {h['workspace']}, tier {h['tier']})", file=sys.stderr)
    if args.cmd == "whoami":
        print(json.dumps(who, indent=2))
        return 0
    if args.cmd == "cleanup":
        return run_cleanup(client, who, args)
    return run_report(client, who, args)


def main() -> None:
    from requests.exceptions import RequestException

    from clearml.backend_api.session.session import LoginError, MissingConfigError

    try:
        sys.exit(cli())
    except KeyboardInterrupt:
        print("\nUser aborted")
        sys.exit(1)
    except (MissingConfigError, LoginError, RequestException) as ex:  # expected: no or bad credentials, no connection
        print(f"\nError: {ex}", file=sys.stderr)
        sys.exit(1)
    # anything else is a bug in the tool: let the traceback show


if __name__ == "__main__":
    main()
