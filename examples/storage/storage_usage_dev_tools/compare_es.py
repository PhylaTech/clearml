"""Compare the report's Metrics estimate with Elasticsearch index sizes (self-hosted ground truth).

Usage: python compare_es.py --report report.json [--es http://127.0.0.1:19200] [--company ID]
Refreshes the events indices, reads _cat/indices, and prints estimate vs primary-store and
total-store size per event type. --forcemerge then repeats after merging away deleted docs.
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import urllib.request
from typing import Dict, List


TYPES = {
    "scalars": "training_stats_scalar",
    "plots": "plot",
    "logs": "log",
    "debug_samples": "training_debug_image",
}
TARGET = 0.20


def es(base: str, path: str, method: str = "GET"):
    req = urllib.request.Request(base + path, method=method)
    with urllib.request.urlopen(req, timeout=300) as r:
        body = r.read().decode()
    return json.loads(body) if body.strip().startswith(("{", "[")) else body


def sizes(base: str) -> Dict[str, dict]:
    es(base, "/events-*/_refresh", "POST")
    rows = es(
        base, "/_cat/indices/events-*?format=json&bytes=b&h=index,docs.count,docs.deleted,store.size,pri.store.size"
    )
    out = {}
    for r in rows:
        for name, t in TYPES.items():
            if r["index"].startswith(f"events-{t}-"):
                o = out.setdefault(name, {"docs": 0, "deleted": 0, "store": 0, "primary": 0})
                o["docs"] += int(r["docs.count"])
                o["deleted"] += int(r["docs.deleted"])
                o["store"] += int(r["store.size"])
                o["primary"] += int(r["pri.store.size"])
    return out


def table(est: dict, wire: dict, es_sizes: dict, label: str) -> List[dict]:
    rows = []
    for name in TYPES:
        e = est.get(name, 0)
        s = es_sizes.get(name, {"docs": 0, "deleted": 0, "store": 0, "primary": 0})
        rows.append(
            {
                "type": name,
                "estimate": e,
                "wire": wire.get(name, 0),
                "es_primary": s["primary"],
                "es_store": s["store"],
                "docs": s["docs"],
                "deleted": s["deleted"],
            }
        )
    tot = {k: sum(r[k] for r in rows) for k in ("estimate", "wire", "es_primary", "es_store", "docs", "deleted")}
    rows.append({"type": "TOTAL", **tot})
    print(f"\n{label}")
    print(
        "suggested factor (es primary / wire): "
        + ", ".join(f"{r['type']}={r['es_primary'] / r['wire']:.3f}" for r in rows[:-1] if r["wire"])
    )
    print(
        f"{'type':<14}{'estimate':>12}{'es primary':>12}{'margin':>9}{'es store':>12}{'margin':>9}{'docs':>9}{'deleted':>9}"
    )
    for r in rows:
        r["margin_vs_primary"] = (r["estimate"] - r["es_primary"]) / r["es_primary"] if r["es_primary"] else None
        r["margin_vs_store"] = (r["estimate"] - r["es_store"]) / r["es_store"] if r["es_store"] else None
        m = lambda v: f"{v:+.1%}" if v is not None else "n/a"  # noqa: E731
        print(
            f"{r['type']:<14}{r['estimate']:>12}{r['es_primary']:>12}{m(r['margin_vs_primary']):>9}{r['es_store']:>12}{m(r['margin_vs_store']):>9}{r['docs']:>9}{r['deleted']:>9}"
        )
    return rows


def count_check(rep: dict, es_sizes: dict) -> List[dict]:
    """Event counts per type, report vs Elasticsearch live docs. Sizes can be off by the calibration margin, but a
    count must match exactly when the report covers every task and model (a capped server total shows up here)."""
    counts: Dict[str, int] = {}
    for u in rep["usages"]:
        if u["category"] == "metrics":
            counts[u["type"]] = counts.get(u["type"], 0) + u["count"]
    rows = []
    print("\nevent counts, report vs Elasticsearch live docs (equal when the report covers everything)")
    for name in TYPES:
        docs = es_sizes.get(name, {}).get("docs", 0)
        rows.append({"type": name, "report": counts.get(name, 0), "es_docs": docs})
        verdict = "ok" if counts.get(name, 0) == docs else "MISMATCH (report %+d)" % (counts.get(name, 0) - docs)
        print(f"{name:<14}{counts.get(name, 0):>12}{docs:>12}  {verdict}")
    if rep["totals"].get("lower_bound_counts"):
        print(f"note: {rep['totals']['lower_bound_counts']} counts are marked as lower bounds in the report")
    return rows


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--report", help="report JSON; default: run the report now (needs CLEARML_CONFIG_FILE set)")
    p.add_argument("--es", default="http://127.0.0.1:19200")
    p.add_argument("--forcemerge", action="store_true")
    p.add_argument("--json-out")
    args = p.parse_args()
    report_path = args.report
    if not report_path:
        if not (os.environ.get("CLEARML_CONFIG_FILE") or os.environ.get("CLEARML_API_HOST")):
            raise SystemExit(
                "set CLEARML_CONFIG_FILE (or CLEARML_API_HOST) so the report does not use the default workspace"
            )
        report_path = os.path.join(tempfile.mkdtemp(), "report.json")
        subprocess.run(
            [sys.executable, "-m", "clearml.cli.storage", "report", "--format", "json", "--output", report_path],
            check=True,
        )
    rep = json.load(open(report_path))
    est, wire = rep["totals"]["metrics_by_type"], rep["totals"]["metrics_wire_by_type"]
    es_sizes = sizes(args.es)
    result = {"before_merge": table(est, wire, es_sizes, "After refresh (target margin +-20%)")}
    result["event_counts"] = count_check(rep, es_sizes)
    if args.forcemerge:
        es(args.es, "/events-*/_forcemerge?max_num_segments=1", "POST")
        result["after_forcemerge"] = table(est, wire, sizes(args.es), "After forcemerge (deleted docs reclaimed)")
    tot = result["before_merge"][-1]
    print(f"\noverall margin vs primary store: {tot['margin_vs_primary']:+.1%} (target within +-{TARGET:.0%})")
    if args.json_out:
        json.dump(result, open(args.json_out, "w"), indent=2)


if __name__ == "__main__":
    main()
