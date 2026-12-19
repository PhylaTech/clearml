"""Group usages by any dimension; render as JSON or text tables."""

from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import attr

from clearml.cli.storage.model import Item, Usage
from clearml.cli.storage.units import human


AGE_BUCKETS = [(7, "<7d"), (30, "7-30d"), (90, "30-90d"), (365, "90-365d")]
DIMENSIONS = ("project", "task", "type", "age", "archived", "hidden", "location", "kind")


def age_bucket(age_days: Optional[float]) -> str:
    if age_days is None:
        return "unknown"
    for limit, label in AGE_BUCKETS:
        if age_days < limit:
            return label
    return ">1y"


def dimension_keys(now: Optional[datetime] = None) -> Dict[str, Callable[[Item, Usage], str]]:
    now = now or datetime.now(timezone.utc)
    return {
        "project": lambda i, u: i.project,
        "task": lambda i, u: f"{i.name} [{i.id[:8]}]",
        "type": lambda i, u: u.type,
        "age": lambda i, u: age_bucket(i.age_days(now)),
        "archived": lambda i, u: "archived" if i.archived else "active",
        "hidden": lambda i, u: "hidden" if i.hidden else "visible",
        "location": lambda i, u: u.location,
        "kind": lambda i, u: i.kind,
    }


def group(items: List[Item], usages: List[Usage], dim: str, now: Optional[datetime] = None) -> List[dict]:
    """Sum usages by one dimension. Rows: key, metrics_bytes, storage_bytes, events, files, items."""
    by_id = {i.id: i for i in items}
    key = dimension_keys(now)[dim]
    rows: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {"metrics_bytes": 0, "storage_bytes": 0, "events": 0, "files": 0, "unsized_files": 0, "_items": set()}
    )
    for u in usages:
        item = by_id[u.item_id]
        r = rows[key(item, u)]
        r["_items"].add(u.item_id)
        if u.category == "metrics":
            r["metrics_bytes"] += u.bytes
            r["events"] += u.count
        else:
            r["storage_bytes"] += u.bytes
            r["files"] += u.count
            r["unsized_files"] += u.unsized
    out = [
        {"key": k, **{f: v for f, v in r.items() if f != "_items"}, "items": len(r["_items"])} for k, r in rows.items()
    ]
    return sorted(out, key=lambda r: r["metrics_bytes"] + r["storage_bytes"], reverse=True)


def totals(usages: List[Usage]) -> dict:
    t: Dict[str, Any] = {"metrics_bytes": 0, "events": 0, "storage_bytes": 0, "files": 0, "unsized_files": 0,
                         "storage_by_location": {}, "metrics_by_type": {}, "storage_by_type": {}, "metrics_wire_bytes": 0, "metrics_wire_by_type": {}, "lower_bound_counts": 0}  # fmt: skip
    for u in usages:
        if u.category == "metrics":
            t["metrics_bytes"] += u.bytes
            t["events"] += u.count
            t["lower_bound_counts"] += u.lower_bound
            t["metrics_by_type"][u.type] = t["metrics_by_type"].get(u.type, 0) + u.bytes
            t["metrics_wire_bytes"] += u.wire_bytes
            t["metrics_wire_by_type"][u.type] = t["metrics_wire_by_type"].get(u.type, 0) + u.wire_bytes
        else:
            t["storage_bytes"] += u.bytes
            t["files"] += u.count
            t["unsized_files"] += u.unsized
            t["storage_by_location"][u.location] = t["storage_by_location"].get(u.location, 0) + u.bytes
            t["storage_by_type"][u.type] = t["storage_by_type"].get(u.type, 0) + u.bytes
    return t


def build_report(meta: dict, items: List[Item], usages: List[Usage], now: Optional[datetime] = None) -> dict:
    return {
        "meta": meta,
        "totals": totals(usages),
        "groups": {d: group(items, usages, d, now) for d in DIMENSIONS},
        "usages": [attr.asdict(u) for u in usages],
    }


def render_table(rep: dict, top: int = 10, dims: Tuple[str, ...] = DIMENSIONS) -> str:
    m, t = rep["meta"], rep["totals"]
    lines = [
        f"Workspace: {m['workspace']['workspace']} ({m['workspace']['tier']}) user={m['workspace']['user']}",
        "Inventory in scope" + (f" ({m['project_filter']})" if m.get("project_filter") else "") + f": {m['counts']}",
        f"Measured {m['measured_items']} of {m['counts_total_items']} items" + (" (limited)" if m["limited"] else ""),
        *(
            [
                f"UNMEASURED {len(m['unmeasured'])} items after retries (not in the totals): "
                + "; ".join(f"{u['name']} [{u['id'][:8]}]: {u['reason']}" for u in m["unmeasured"][:5])
            ]
            if m.get("unmeasured")
            else []
        ),  # fmt: skip
        *(
            [
                "File hosts that did not answer, so sampled files there were not sized (counted as unsized): "
                + "; ".join(f"{h['host']} ({h['reason']}): {h['files_skipped']} files" for h in m["unreachable_hosts"])
            ]
            if m.get("unreachable_hosts")
            else []
        ),  # fmt: skip
        f"Excluded shared/public entities: {m['shared_excluded']}",
        "",
        f"Metrics (estimated): {human(t['metrics_bytes'])} in {t['events']} events"
        + (f" (at least: {t['lower_bound_counts']} event counts hit a server limit and are lower bounds)" if t.get("lower_bound_counts") else ""),
        "  by type: " + ", ".join(f"{k}={human(v)}" for k, v in sorted(t["metrics_by_type"].items())),
        f"Storage: {human(t['storage_bytes'])} in {t['files']} files ({t['unsized_files']} unsized)",
        "  by location: " + ", ".join(f"{k}={human(v)}" for k, v in sorted(t["storage_by_location"].items())),
        "  by type: " + ", ".join(f"{k}={human(v)}" for k, v in sorted(t["storage_by_type"].items())),
        "",
        "Method: " + m["method"],
    ]
    for d in dims:
        rows = rep["groups"][d][:top]
        lines += ["", f"By {d}" + (f" (top {top} of {len(rep['groups'][d])})" if len(rep["groups"][d]) > top else "")]
        w = max([len(r["key"]) for r in rows] + [len(d)])
        lines.append(f"{d:<{w}}  {'metrics':>10}  {'storage':>10}  {'events':>9}  {'files':>6}  {'items':>5}")
        for r in rows:
            lines.append(
                f"{r['key']:<{w}}  {human(r['metrics_bytes']):>10}  {human(r['storage_bytes']):>10}  "
                f"{r['events']:>9}  {r['files']:>6}  {r['items']:>5}"
            )
    return "\n".join(lines)
