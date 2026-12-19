"""Publish a report into ClearML as a "Storage usage" task, and write opt-in per-task size properties.

One task is reused across runs (found by project, name and a fixed tag) and iteration = run
index, so every scalar series becomes a trend line on one Scalars page. The task is created with
`Task.create(...)` and never `Task.init`, so nothing about the local machine is captured: no git
repo, diff, installed packages, console output or resource monitoring. Task.create writes an
auto comment containing the local user and host name, which is overwritten right away.

`build_payload` is pure (report in, plots/tables/scalars out) so it is unit-tested without a server.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from clearml.cli.storage.client import Client, WriteClient
from clearml.cli.storage.model import Item, Usage
from clearml.cli.storage.report import AGE_BUCKETS
from clearml.cli.storage.residual import likely_causes
from clearml.cli.storage.units import human


TOOL_TAG = "clearml-storage-usage"
DEFAULT_PROJECT = "Storage usage"
TASK_NAME = "Storage usage"
COMMENT = "Written by clearml-storage. Estimates, not billed figures: see the Configuration tab for the method."
MB = 1_000_000
AGE_ORDER = [label for _, label in AGE_BUCKETS] + [">1y", "unknown"]


def mb(n: float) -> float:
    return round(n / MB, 3)


# The web UI sizes every plot card of a task by the tallest `layout.height` among its plots (default 450) and draws a
# table 30 px shorter than its card, so no plot sets a height: one short table would otherwise leave dead space under
# it in every card. A table of header plus 12 rows of 30 px fits the default.
TOP_ROWS = 12


def _bars(title: str, x_title: str, y_title: str, rows: List[dict], horizontal: bool = False) -> dict:
    """Plotly figure (as a dict) with metrics and storage bars for the grouped rows."""
    keys = [r["key"] for r in rows]
    shown = [k if len(k) <= 40 else "..." + k[-37:] for k in keys]  # long nested names keep their tail; hover shows all
    series = [
        ("Metrics (estimated)", [mb(r["metrics_bytes"]) for r in rows]),
        ("Storage", [mb(r["storage_bytes"]) for r in rows]),
    ]
    data = [
        {"type": "bar", "name": name, "x": vals if horizontal else shown, "y": shown if horizontal else vals,
         "customdata": keys, "hovertemplate": "%{customdata}: %{" + ("x" if horizontal else "y") + "} MB<extra>" + name + "</extra>",
         **({"orientation": "h"} if horizontal else {})}
        for name, vals in series
    ]  # fmt: skip
    value_axis = {"title": "MB (decimal)", "gridcolor": "#e5e5e5"}
    layout = {
        "title": title,
        "barmode": "stack" if horizontal else "group",
        "xaxis": value_axis if horizontal else {"title": x_title, "type": "category"},
        "yaxis": {"type": "category", "automargin": True} if horizontal else {**value_axis, "automargin": True},
        "legend": {"orientation": "h", "y": 1.12},
    }
    return {"data": data, "layout": layout}


def build_payload(rep: dict, items: List[Item], usages: List[Usage], web: str, top: int = TOP_ROWS, run: int = 0) -> dict:
    g, t = rep["groups"], rep["totals"]
    by_age = sorted(g["age"], key=lambda r: AGE_ORDER.index(r["key"]) if r["key"] in AGE_ORDER else 99)
    projects = list(reversed(g["project"][:15]))  # plotly draws horizontal bars bottom-up: largest on top
    types = [(k, v) for k, v in sorted(t["metrics_by_type"].items(), key=lambda kv: -kv[1]) if v]
    plots = [
        ("Usage by project (top 15)", _bars("Usage by project (top 15)", "", "Project", projects, horizontal=True)),
        ("Usage by age (last update)", _bars("Usage by age (last update)", "Age", "", by_age)),
        ("Archived vs active", _bars("Archived vs active", "", "", g["archived"])),
        ("Hidden vs visible", _bars("Hidden vs visible", "", "", g["hidden"])),
        ("Usage by kind", _bars("Usage by kind", "", "", g["kind"])),
        (
            "Metrics by event type",
            {
                "data": [{"type": "pie", "labels": [k for k, _ in types], "values": [mb(v) for _, v in types],
                          "textinfo": "label+percent", "hovertemplate": "%{label}: %{value} MB<extra></extra>"}],
                "layout": {"title": "Metrics by event type (estimated, MB)"},
            },
        ),
    ]  # fmt: skip

    by_id = {i.id: i for i in items}
    per_item: Dict[str, Dict[str, float]] = {}
    for u in usages:
        d = per_item.setdefault(u.item_id, {"metrics": 0, "storage": 0})
        d["metrics" if u.category == "metrics" else "storage"] += u.bytes
    ranked = sorted(per_item.items(), key=lambda kv: -(kv[1]["metrics"] + kv[1]["storage"]))[:top]
    header = ["Name", "Kind", "Total MB", "Metrics MB", "Storage MB", "Project", "Archived", "Id"]
    rows = [header]
    for iid, d in ranked:
        i = by_id[iid]
        rows.append([i.name, i.kind, mb(d["metrics"] + d["storage"]), mb(d["metrics"]), mb(d["storage"]), i.project,
                     "yes" if i.archived else "no", iid])  # fmt: skip
    tables = [("Largest items", rows)]  # a fixed title: a new run adds an iteration to the same plot
    summary = [
        ["Metric", "Value (sizes are decimal: 1 MB = 10^6 bytes, unlike the web UI)"],
        ["Run", run],
        ["Workspace", rep["meta"]["workspace"]["workspace"]],
        ["Items measured", f"{rep['meta']['measured_items']} of {rep['meta']['counts_total_items']}"],
        ["Project filter", rep["meta"].get("project_filter") or "(none)"],
        ["Metrics (estimated)", human(t["metrics_bytes"])],
        ["Storage", human(t["storage_bytes"])],
        ["Events", f"{t['events']}" + (f" (at least: {t['lower_bound_counts']} counts are lower bounds)" if t.get("lower_bound_counts") else "")],
        ["Files", t["files"]],
        ["Files without a size", t["unsized_files"]],
    ]
    scalars = [
        ("Totals (MB)", "metrics", mb(t["metrics_bytes"])),
        ("Totals (MB)", "storage", mb(t["storage_bytes"])),
        ("Totals (MB)", "total", mb(t["metrics_bytes"] + t["storage_bytes"])),
        *[("Metrics by type (MB)", k, mb(v)) for k, v in t["metrics_by_type"].items()],
        *[("Storage by location (MB)", k, mb(v)) for k, v in t["storage_by_location"].items()],
        *[("Inventory (items)", k, v) for k, v in rep["meta"]["counts"].items()],
    ]
    if "residual" in rep:
        r = rep["residual"]
        scalars += [
            ("Residual vs billed Metrics (MB)", "billed", mb(r["billed_bytes"])),
            ("Residual vs billed Metrics (MB)", "explained", mb(r["explained_bytes"])),
            ("Residual vs billed Metrics (MB)", "unexplained", mb(r["residual_bytes"])),
        ]
        share = f"{r['explained_share']:.1%}" if r["explained_share"] is not None else "n/a"
        summary += [["Billed Metrics", human(r["billed_bytes"])], ["Explained share", share]]
    cause_rows = [["Cause", "Measurable from the client", "Evidence"]] + [
        [c["cause"], "yes" if c["measurable_from_client"] else "no", c["evidence"]]
        for c in (rep["residual"]["likely_causes"] if "residual" in rep else likely_causes(items, usages, rep["meta"]))
    ]  # without --billed the same causes are listed: they say what could make a billed figure differ
    tables.append(("Likely causes of the residual", cause_rows))
    tables.insert(0, ("Summary", summary))
    return {
        "plots": plots,
        "tables": tables,
        "scalars": scalars,
        "config": {"method": rep["meta"]["method"], "run": run},
    }


def find_task(read: Client, project: str) -> Optional[dict]:
    """The reused report task: same project, fixed name and tag. Returns {id, last_iteration} or None."""
    projects = read.call("projects", "get_all_ex", name=f"^{_re_escape(project)}$", only_fields=["id"]).get(
        "projects", []
    )
    if not projects:
        return None
    tasks = read.call(
        "tasks", "get_all_ex", project=[projects[0]["id"]], name=f"^{_re_escape(TASK_NAME)}$", tags=[TOOL_TAG],
        only_fields=["id", "last_iteration"], order_by=["-last_update"], page=0, page_size=1,
    ).get("tasks", [])  # fmt: skip
    return tasks[0] if tasks else None


def _re_escape(s: str) -> str:
    import re

    return re.escape(s)


def publish(
    read: Client,
    rep: dict,
    items: List[Item],
    usages: List[Usage],
    web: str,
    project: str = DEFAULT_PROJECT,
    top: int = TOP_ROWS,
) -> dict:
    from clearml import Task

    existing = find_task(read, project)
    run = (existing["last_iteration"] + 1) if existing else 0
    payload = build_payload(rep, items, usages, web, top, run)
    if existing:
        task = Task.get_task(task_id=existing["id"])
        task.mark_started(force=True)
    else:
        task = Task.create(
            project_name=project, task_name=TASK_NAME, task_type=Task.TaskTypes.monitor,
            add_task_init_call=False, detect_repository=False, packages=False,
        )  # fmt: skip
        task.set_comment(COMMENT)  # replaces the auto comment that carries the local user and host name
        task.add_tags([TOOL_TAG])
        task.mark_started(force=True)
    logger = task.get_logger()
    for title, figure in payload["plots"]:
        logger.report_plotly(title=title, series="usage", figure=figure, iteration=run)
    for title, rows in payload["tables"]:
        widths = {"Largest items": [3, 1, 1, 1, 1, 3, 1, 5]}.get(title)  # name and project, then the 32 character id
        logger.report_table(
            title=title, series="usage", iteration=run, table_plot=rows,
            extra_data={"columnwidth": widths} if widths else None,
        )
    for title, series, value in payload["scalars"]:
        logger.report_scalar(title=title, series=series, value=value, iteration=run)
    task.connect_configuration(payload["config"], name="report")
    task.flush(wait_for_uploads=True)
    task.mark_completed(force=True)
    return {
        "task_id": task.id,
        "run": run,
        "project": project,
        "url": task.get_output_log_web_page().replace("/output/log", ""),
    }


# Column headers in the web UI show "properties.<name>" and truncate at about 22 characters, so the names
# are short and put the unit first: they stay distinguishable when truncated.
PROP_NAMES = ("mb_total", "mb_metrics", "mb_storage", "file_count", "updated")


def property_values(metrics: float, storage: float, files: int, when: str) -> Dict[str, str]:
    """Plain decimal strings: the server sorts numeric property values numerically, so a column of
    these sorts correctly both ways and stays readable."""
    return {
        "mb_total": f"{mb(metrics + storage):.3f}",
        "mb_metrics": f"{mb(metrics):.3f}",
        "mb_storage": f"{mb(storage):.3f}",
        "file_count": str(files),
        "updated": when,
    }


def property_plan(items: List[Item], usages: List[Usage]) -> Dict[str, Dict[str, str]]:
    """Task id -> properties for editable tasks, dataset versions and report tasks (models have no user
    properties; published tasks cannot be edited, so they are left out)."""
    when = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    sums: Dict[str, List[float]] = {}
    for u in usages:
        s = sums.setdefault(u.item_id, [0, 0, 0])
        s[0 if u.category == "metrics" else 1] += u.bytes
        s[2] += u.count if u.category == "storage" else 0
    return {
        i.id: property_values(sums[i.id][0], sums[i.id][1], int(sums[i.id][2]), when)
        for i in items
        if i.kind != "model" and i.status != "published" and i.id in sums  # the server refuses edits to published tasks
    }


def write_properties(write: WriteClient, plan: Dict[str, Dict[str, str]], workers: int = 8) -> Dict[str, int]:
    def one(entry: Tuple[str, Dict[str, str]]) -> bool:
        task_id, props = entry
        try:
            write.call(
                "tasks", "edit_hyper_params", task=task_id, replace_hyperparams="none",
                hyperparams=[{"section": "properties", "name": k, "value": v, "type": "str"} for k, v in props.items()],
            )  # fmt: skip
            return True
        except Exception:
            return False

    with ThreadPoolExecutor(workers) as pool:
        results = list(pool.map(one, plan.items()))
    return {"written": sum(results), "failed": len(results) - sum(results)}
