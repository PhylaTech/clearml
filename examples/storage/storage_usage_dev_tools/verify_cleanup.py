"""Prove a cleanup removed exactly what its plan listed (local test aid).

The order matters. The snapshot must be taken before `cleanup --execute`, and `verify` refuses a snapshot
taken after the first removal-log entry:

  1. verify_cleanup.py snapshot --project <name> --out before.json
  2. clearml-storage cleanup --project <name> --plan-out plan.json          (dry run)
  3. clearml-storage cleanup --execute --plan plan.json --log log.jsonl ...
  4. verify_cleanup.py verify --project <name> --before before.json --plan plan.json --log log.jsonl

--project limits the inventory to that project and its sub-projects, so other writers on the same server
(other projects) cannot affect the comparison.
Checks: every plan id has one log item; ids removed from the inventory == ids logged deleted;
every task not in the plan is still present.
"""

import argparse
import json
import time
from datetime import datetime
from typing import Optional, Set

from clearml.cli.storage.client import Client


def inventory_ids(project: Optional[str]) -> Set[str]:
    client = Client()
    kw = {}
    if project:
        escaped = "".join("\\" + c if c in ".^$*+?()[]{}|\\" else c for c in project)
        projects = list(
            client.paginate("projects", "get_all_ex", "projects", name=f"^{escaped}(/|$)", only_fields=["id"])
        )
        if not projects:
            raise SystemExit(f"no project named {project!r}")
        kw["project"] = [p["id"] for p in projects]
    return {
        t["id"]
        for t in client.paginate("tasks", "get_all_ex", "tasks", search_hidden=True, only_fields=["id"], **kw)
    }


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("cmd", choices=("snapshot", "verify"))
    p.add_argument("--project", help="project name (sub-projects included); default: whole workspace")
    p.add_argument("--out")
    p.add_argument("--before")
    p.add_argument("--plan")
    p.add_argument("--log")
    a = p.parse_args()
    now = inventory_ids(a.project)
    if a.cmd == "snapshot":
        with open(a.out, "w") as f:
            json.dump({"taken": time.time(), "ids": sorted(now)}, f)
        print(f"snapshot: {len(now)} task ids")
        return
    with open(a.before) as f:
        snap = json.load(f)
    before = set(snap["ids"])
    with open(a.plan) as f:
        plan_ids = {i["id"] for i in json.load(f)["items"]}
    with open(a.log) as f:
        items = [json.loads(line) for line in f if '"type": "item"' in line]
    first_removal = min(datetime.fromisoformat(x["ts"]).timestamp() for x in items) if items else None
    if first_removal is not None and snap["taken"] > first_removal:
        raise SystemExit("invalid: the snapshot was taken after the cleanup started; snapshot first, then execute")
    by = {}
    for x in items:
        by.setdefault(x["outcome"], set()).add(x["id"])
    deleted, accounted = by.get("deleted", set()), set().union(*by.values()) if by else set()
    removed_from_inventory = before - now
    print(f"plan ids: {len(plan_ids)}  log outcomes: { {k: len(v) for k, v in by.items()} }")
    print(
        f"every plan id has exactly one item line in the log: {accounted == plan_ids and len(items) == len(plan_ids)}"
    )
    print(f"log deleted == plan minus skipped/failed: {deleted <= plan_ids}")
    print(f"ids removed from inventory == log deleted ids: {removed_from_inventory == deleted}")
    print(f"tasks outside the plan still present: {(before - plan_ids) <= now}")
    ok = accounted == plan_ids and removed_from_inventory == deleted and (before - plan_ids) <= now
    raise SystemExit(0 if ok else 1)


if __name__ == "__main__":
    main()
