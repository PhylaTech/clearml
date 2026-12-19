"""Cleanup in two steps: a dry run writes a plan; execute acts only on the ids in that plan.

Plan = which items, chosen by filters at dry-run time. Execute never evaluates filters: it
re-checks each planned item against the server, skips with a recorded reason anything that
changed, and records an outcome for every task and every file. One failing file or task never
aborts the run. Plan and log never contain credentials (only api host, workspace, user).

What the ClearML API can and cannot do (events service, checked in the SDK v2_23 schema and on
clearml-server 2.4.0): tasks.delete (whole task, its events, output models, and returns the artifact and
model file urls but NOT the files that debug sample and plot events refer to, so those are read from the
events of the task and of its output models before the task is deleted), events.clear_task_log (console
logs, optional keep window), events.delete_for_task (all events of one task). There is no call that deletes only some scalar/plot/debug-sample events,
so trimming selected metrics is not possible; only logs can be trimmed in place.
"""

import contextlib
import fnmatch
import json
import signal
import threading
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import attr
from dateutil import parser as dateparser

from clearml.cli.storage.client import WriteClient
from clearml.cli.storage.events import entity_file_urls
from clearml.cli.storage.inventory import output_model_ids
from clearml.cli.storage.model import Item, Usage


PLAN_VERSION = 1
ACTIONS = ("delete", "trim-logs")
MERGE_NOTE = (
    "Freed Elasticsearch space appears only after segment merges, which this tool does not force; "
    "on a hosted workspace the billed figure also changes only after the daily recompute."
)


class GuardError(RuntimeError):
    pass


@attr.s(auto_attribs=True)
class Filters:
    project: Optional[str] = None  # glob on the project path
    older_than_days: Optional[float] = None  # by last update
    archived: str = "yes"  # yes | no | any
    kinds: Tuple[str, ...] = ("task",)  # task | dataset
    hidden: str = "any"
    min_bytes: int = 0  # estimated metrics + storage bytes (delete) or log bytes (trim-logs)


@attr.s(auto_attribs=True)
class PlanItem:
    id: str
    kind: str
    name: str
    project: str
    last_update: Optional[str]
    archived: bool
    status: str
    est_bytes: int
    est_metrics_bytes: int
    est_storage_bytes: int
    log_events: int
    last_change: Optional[str] = None


@attr.s(auto_attribs=True)
class Plan:
    workspace: dict  # api_server, workspace, company_id, user. No credentials.
    action: str
    filters: dict
    keep_seconds: int
    items: List[PlanItem]
    created: str = attr.ib(factory=lambda: datetime.now(timezone.utc).isoformat())
    version: int = PLAN_VERSION

    @property
    def total_bytes(self) -> int:
        return sum(i.est_bytes for i in self.items)

    def dump(self, path: str) -> None:
        with open(path, "w") as f:
            json.dump(attr.asdict(self), f, indent=2)
            f.write("\n")

    @classmethod
    def load(cls, path: str) -> "Plan":
        with open(path) as f:
            d = json.load(f)
        if d.get("version") != PLAN_VERSION:
            raise GuardError(f"unsupported plan version {d.get('version')!r}")
        return cls(**{**d, "items": [PlanItem(**i) for i in d["items"]]})


def select(
    items: List[Item],
    usages: List[Usage],
    f: Filters,
    action: str,
    now: Optional[datetime] = None,
    output_models: Optional[Dict[str, List[str]]] = None,
) -> List[PlanItem]:
    """Plan items for the filters. Deleting a task also deletes its output models, so their usage counts
    toward the task's estimate (`output_models` maps a task id to its output model ids)."""
    now = now or datetime.now(timezone.utc)
    metrics: Dict[str, int] = {}
    storage: Dict[str, int] = {}
    log_bytes: Dict[str, int] = {}
    log_events: Dict[str, int] = {}
    owner = {m: t for t, models in (output_models or {}).items() for m in models}
    for u in usages:
        if u.category == "storage" and u.location != "hosted":
            continue  # execute only removes files on the workspace file server, so only those count as freed
        target = metrics if u.category == "metrics" else storage
        key = owner.get(u.item_id, u.item_id)
        target[key] = target.get(key, 0) + u.bytes
        if u.type == "logs":
            log_bytes[u.item_id] = u.bytes
            log_events[u.item_id] = u.count
    out = []
    for i in items:
        if i.kind not in f.kinds or i.kind == "model":
            continue
        if f.project and not fnmatch.fnmatch(i.project, f.project):
            continue
        if f.archived != "any" and i.archived != (f.archived == "yes"):
            continue
        if f.hidden != "any" and i.hidden != (f.hidden == "yes"):
            continue
        age = i.age_days(now)
        if f.older_than_days is not None and (age is None or age < f.older_than_days):
            continue
        if action == "trim-logs":
            est = log_bytes.get(i.id, 0)
            if not log_events.get(i.id):
                continue
        else:
            est = metrics.get(i.id, 0) + storage.get(i.id, 0)
        if est < f.min_bytes:
            continue
        out.append(
            PlanItem(
                i.id, i.kind, i.name, i.project, i.last_update.isoformat() if i.last_update else None, i.archived,
                i.status, est, metrics.get(i.id, 0), storage.get(i.id, 0), log_events.get(i.id, 0), i.last_change,
            )
        )  # fmt: skip
    return sorted(out, key=lambda p: p.est_bytes, reverse=True)


def check_guards(plan: Plan, who: dict, workspace: Optional[str]) -> None:
    if not workspace:
        raise GuardError("--workspace <name> is required to execute")
    if workspace != who["workspace"]:
        raise GuardError(f"--workspace {workspace!r} does not match the workspace in use, {who['workspace']!r}")
    for key in ("api_server", "workspace", "company_id"):
        if plan.workspace.get(key) != who.get(key):
            raise GuardError(f"plan was made for {key}={plan.workspace.get(key)!r}, current is {who.get(key)!r}")


def _parse(ts: Optional[str]) -> Optional[datetime]:
    return dateparser.parse(ts) if ts else None


def recheck(p: PlanItem, current: Optional[dict], allow_published: bool, archived_required: str) -> Optional[str]:
    """Return a skip reason, or None when the item still matches the plan."""
    if current is None:
        return "already gone"
    if _parse(current.get("last_update")) != _parse(p.last_update):
        return "changed since plan (last_update moved)"
    if current.get("last_change") != p.last_change:
        return "changed since plan (task was edited)"
    archived = "archived" in (current.get("system_tags") or [])
    if archived_required == "yes" and not archived:
        return "no longer archived"
    if archived_required == "no" and archived:
        return "now archived"
    if current.get("status") == "in_progress":
        return "task is running (status in_progress)"
    if current.get("status") == "published" and not allow_published:
        return "published task (needs --allow-published)"
    return None


def default_is_fileserver(uri: str) -> bool:
    from clearml.cli.storage.estimate import hosted_hosts

    return urlparse(uri).netloc in hosted_hosts()


def default_delete_file(uri: str) -> bool:
    from clearml.storage.helper import StorageHelper

    helper = StorageHelper.get(uri)
    if helper is None:
        raise RuntimeError(f"no storage driver or credentials for {uri.split(':')[0]}://")
    return bool(helper.delete(uri, silent=True))


class RemovalLog:
    def __init__(self, path: str) -> None:
        self.path = path
        self.f = open(path, "x")  # one log per execution: never append to or overwrite an earlier one

    def write(self, **entry) -> None:
        self.f.write(json.dumps({"ts": datetime.now(timezone.utc).isoformat(), **entry}) + "\n")
        self.f.flush()

    def close(self) -> None:
        self.f.close()


def execute(
    plan: Plan,
    read,
    write: WriteClient,
    log: RemovalLog,
    allow_published: bool = False,
    delete_file: Callable[[str], bool] = default_delete_file,
    is_fileserver: Callable[[str], bool] = default_is_fileserver,
) -> dict:
    ids = [i.id for i in plan.items]
    current: Dict[str, dict] = {}
    for n in range(0, len(ids), 100):
        for t in read.call(
            "tasks", "get_all_ex", id=ids[n:n + 100], search_hidden=True,
            only_fields=["id", "last_update", "last_change", "system_tags", "status", "models.output.model"],
        ).get("tasks", []):  # fmt: skip
            current[t["id"]] = t
    required = plan.filters.get("archived", "any")
    counts: Dict[str, int] = {}
    with _finish_item_on_sigint() as stop:
        for n, p in enumerate(plan.items):
            if stop.hit:  # Ctrl-C: the item in progress was finished completely, the rest were not started
                log.write(type="run", outcome="interrupted", not_started=len(plan.items) - n)
                counts["not started"] = len(plan.items) - n
                break
            _execute_item(
                plan, p, current, required, read, write, log, allow_published, delete_file, is_fileserver, counts
            )
    return {"outcomes": counts, "note": MERGE_NOTE}


class _SigintFlag:
    hit = False


@contextlib.contextmanager
def _finish_item_on_sigint():
    """Turn the first Ctrl-C into a flag checked between items, so a task is never left half removed (its
    record deleted but its files not). A second Ctrl-C raises as usual. Only the main thread can do this."""
    flag = _SigintFlag()
    if threading.current_thread() is not threading.main_thread():
        yield flag
        return
    previous = signal.getsignal(signal.SIGINT)

    def handler(signum, frame):
        flag.hit = True
        signal.signal(signal.SIGINT, previous)  # the next Ctrl-C interrupts immediately

    signal.signal(signal.SIGINT, handler)
    try:
        yield flag
    finally:
        signal.signal(signal.SIGINT, previous)


def _execute_item(plan, p, current, required, read, write, log, allow_published, delete_file, is_fileserver, counts):
    base = {"id": p.id, "name": p.name, "project": p.project, "action": plan.action, "est_bytes": p.est_bytes}
    reason = recheck(p, current.get(p.id), allow_published, required)
    if reason:
        outcome = "skipped"
        log.write(type="item", outcome=outcome, reason=reason, **base)
    elif plan.action == "delete":
        outcome = _delete_task(p, current[p.id], read, write, log, base, delete_file, is_fileserver)
    else:
        outcome = _trim_logs(p, write, log, base, plan.keep_seconds)
    counts[outcome] = counts.get(outcome, 0) + 1


def _deleted_models(read, model_ids: List[str]) -> set:
    """Output models that no longer exist. One that another task still uses is kept, and so are its files."""
    if not model_ids:
        return set()
    try:
        left = {m["id"] for m in read.call("models", "get_all_ex", id=model_ids, only_fields=["id"]).get("models", [])}
    except Exception:
        return set()  # cannot tell: leave the files rather than delete a model's files while it may still exist
    return set(model_ids) - left


def _delete_task(
    p: PlanItem, task: dict, read, write: WriteClient, log: RemovalLog, base: dict, delete_file, is_fileserver
) -> str:
    models = output_model_ids(task)
    try:  # the files are unreachable once the events are gone, so do not delete anything without them
        by_entity = {p.id: entity_file_urls(read, p.id)}
        by_entity.update({m: entity_file_urls(read, m, is_model=True) for m in models})
    except Exception as ex:
        log.write(type="item", outcome="failed", error=f"could not list event files: {ex}", **base)
        return "failed"
    try:
        res = write.call(
            "tasks", "delete", task=p.id, return_file_urls=True, delete_output_models=True,
            delete_external_artifacts=False,
            force=p.kind == "dataset",  # the server refuses to delete a finalized dataset version without force
        )  # fmt: skip
    except Exception as ex:
        log.write(type="item", outcome="failed", error=str(ex), **base)
        return "failed"
    if not res.get("deleted"):
        log.write(type="item", outcome="failed", error="server reported deleted=false", **base)
        return "failed"
    urls = res.get("urls") or {}
    returned = {u for key in ("artifact_urls", "model_urls", "event_urls") for u in (urls.get(key) or []) if u}
    gone = _deleted_models(read, models)
    wanted = set(by_entity[p.id]).union(*(by_entity[m] for m in gone))
    everything = sorted(returned | wanted)
    uris = [u for u in everything if is_fileserver(u)]
    for uri in everything:
        if uri not in uris:  # a user's own bucket is never touched, whichever kind of file it holds
            log.write(
                type="file", id=p.id, action="delete-file", uri=uri, outcome="skipped",
                reason="outside the workspace file server",
            )  # fmt: skip
    failed = 0
    for uri in uris:
        try:
            ok = delete_file(uri)
            error = None if ok else "not deleted (missing, refused or no credentials)"
        except Exception as ex:
            ok, error = False, str(ex)
        failed += not ok
        log.write(
            type="file", id=p.id, action="delete-file", uri=uri, outcome="deleted" if ok else "failed", error=error
        )
    log.write(
        type="item", outcome="deleted", files=len(uris), files_failed=failed,
        files_skipped=len(everything) - len(uris), **base,
    )  # fmt: skip
    return "deleted"


def _trim_logs(p: PlanItem, write: WriteClient, log: RemovalLog, base: dict, keep_seconds: int) -> str:
    try:
        body = {"threshold_sec": keep_seconds} if keep_seconds else {}
        res = write.call("events", "clear_task_log", task=p.id, **body)
    except Exception as ex:
        log.write(type="item", outcome="failed", error=str(ex), **base)
        return "failed"
    log.write(type="item", outcome="trimmed", deleted_events=res.get("deleted"), **base)
    return "trimmed"
