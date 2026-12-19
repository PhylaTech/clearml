"""Scope guard for writes on non-local servers.

On a hosted workspace every write must stay inside one scratch project tree. The CLI requires
`--only-under <project>` for any write there and runs these checks before touching anything:

- `under`: exact project or a "/"-separated sub-project of it (not a sibling that merely shares a prefix).
- `assert_plan_in_scope`: every planned item's recorded project is in scope.
- `assert_live_in_scope`: asks the server for each task's CURRENT project id and checks it against the
  ids of the scope project tree, so a task moved after the plan was made is caught.
- `WriteClient(allowed_ids=...)` then refuses any call whose task is not in the vetted set.
"""

import re
from typing import Dict, List, Tuple
from urllib.parse import urlparse

from clearml.cli.storage.client import Client


LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


class ScopeError(RuntimeError):
    pass


def is_local(host: str) -> bool:
    return (urlparse(host).hostname or "") in LOCAL_HOSTS


def under(project: str, prefix: str) -> bool:
    return project == prefix or project.startswith(prefix.rstrip("/") + "/")


def assert_plan_in_scope(items: List[Tuple[str, str]], prefix: str) -> str:
    """items: (task id, project path). Raises ScopeError naming every offender; returns a summary line."""
    bad = [(i, p) for i, p in items if not under(p, prefix)]
    if bad:
        raise ScopeError(
            f"{len(bad)} of {len(items)} items are outside {prefix!r}: "
            + ", ".join(f"{i[:8]} ({p})" for i, p in bad[:10])
        )
    by_project: Dict[str, int] = {}
    for _, p in items:
        by_project[p] = by_project.get(p, 0) + 1
    return f"scope assertion OK: {len(items)} items, all under {prefix!r}: " + ", ".join(
        f"{p}={n}" for p, n in sorted(by_project.items())
    )


def scope_project_ids(read: Client, prefix: str) -> Dict[str, str]:
    """id -> name for the scope project and all its sub-projects (hidden ones included)."""
    found = read.call(
        "projects", "get_all_ex", name=f"^{re.escape(prefix)}(/.*)?$", search_hidden=True, only_fields=["id", "name"],
        page=0, page_size=500,
    ).get("projects", [])  # fmt: skip
    return {p["id"]: p["name"] for p in found if under(p["name"], prefix)}


def assert_live_in_scope(read: Client, ids: List[str], prefix: str) -> str:
    scope = scope_project_ids(read, prefix)
    if not scope:
        raise ScopeError(f"scope project {prefix!r} not found in this workspace")
    outside = []
    seen = set()
    for n in range(0, len(ids), 100):
        for t in read.call(
            "tasks", "get_all_ex", id=ids[n:n + 100], search_hidden=True, only_fields=["id", "project"],
            page=0, page_size=100,
        ).get("tasks", []):  # fmt: skip
            seen.add(t["id"])
            if (t.get("project") or {}).get("id") not in scope:
                outside.append(t["id"])
    missing = [i for i in ids if i not in seen]  # already gone: the executor reports it, no write happens
    if outside:
        raise ScopeError(
            f"{len(outside)} tasks currently live outside {prefix!r}: " + ", ".join(o[:8] for o in outside[:10])
        )
    return (
        f"live scope check OK: {len(seen)} tasks in {len(scope)} projects under {prefix!r} "
        f"({len(missing)} already gone)"
    )
