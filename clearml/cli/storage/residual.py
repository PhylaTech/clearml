"""Compare the estimated Metrics bytes with the billed Metrics figure and name the gap."""

from typing import List

from clearml.cli.storage.report import group
from clearml.cli.storage.units import UNIT_NOTE, human


def likely_causes(items, usages, meta: dict) -> List[dict]:
    """What can make a billed Metrics figure differ from the estimate, measured where the client can."""
    archived = next((g for g in group(items, usages, "archived") if g["key"] == "archived"), None)
    hidden = next((g for g in group(items, usages, "hidden") if g["key"] == "hidden"), None)
    causes: List[dict] = []
    if meta["limited"]:
        causes.append(
            _cause(
                "partial run",
                True,
                f"only {meta['measured_items']} of {meta['counts_total_items']} items measured (--limit)",
            )
        )
    if archived:
        causes.append(
            _cause(
                "archived tasks still hold events",
                True,
                f"{archived['events']} events in {archived['items']} archived items are included in the estimate; archive frees nothing, delete does",
            )
        )
    if hidden:
        causes.append(
            _cause(
                "hidden tasks (datasets, pipeline steps)",
                True,
                f"{hidden['items']} hidden items are included in the estimate",
            )
        )
    shared = sum(meta["shared_excluded"].values())
    if shared:
        causes.append(
            _cause(
                "shared public examples",
                True,
                f"{shared} entities owned by other companies were excluded; they should not be billed to you",
            )
        )
    unsized = sum(u.unsized for u in usages)
    if unsized:
        causes.append(
            _cause(
                "unsized files",
                True,
                f"{unsized} files could not be sized; this affects storage, not the Metrics figure",
            )
        )
    causes += [
        _cause("deleted events not yet merged away", False, "task delete uses delete_by_query; Elasticsearch frees disk at later segment merges. Cannot be measured from the client"),
        _cause("orphaned events", False, "events whose task no longer exists are not listed by any client API. Needs a server-side aggregation or a support ticket"),
        _cause("index overhead and replicas", False, "billing may count stored bytes, not wire JSON bytes. Cannot be measured from the client; self-hosted ground truth sets the margin"),
        _cause("duplicate keys stored as separate documents", False, "one hosted task kept 149,316 scalar events that share (task, metric, variant, iteration); self-hosted 2.4.0 derives the document id from that key and keeps one document each, so a hosted store can hold more documents than the same writes make on a self-hosted one. Cannot be measured from the client"),
        _cause("daily recompute lag", False, "hosted usage is recomputed once a day, so recent deletes may not show yet"),
    ]  # fmt: skip
    return causes


def residual(billed: int, items, usages, meta: dict) -> dict:
    explained = sum(u.bytes for u in usages if u.category == "metrics")
    gap = billed - explained
    return {
        "billed_bytes": billed,
        "explained_bytes": explained,
        "explained_share": explained / billed if billed else None,
        "residual_bytes": gap,
        "note": "residual is negative: the estimate exceeds the billed figure" if gap < 0 else None,
        "likely_causes": likely_causes(items, usages, meta),
    }


def _cause(name: str, measurable: bool, evidence: str) -> dict:
    return {"cause": name, "measurable_from_client": measurable, "evidence": evidence}


def render_residual(r: dict) -> str:
    share = f"{r['explained_share']:.1%}" if r["explained_share"] is not None else "n/a"
    lines = [
        "",
        "Residual (billed Metrics figure vs estimate)",
        f"  billed:     {human(r['billed_bytes'])}",
        f"  explained:  {human(r['explained_bytes'])} ({share} of billed)",
        f"  unexplained: {human(r['residual_bytes'])}",
        f"  sizes: {UNIT_NOTE}",
    ]
    if r["note"]:
        lines.append(f"  note: {r['note']}")
    lines.append("  likely causes:")
    for c in r["likely_causes"]:
        tag = "measured" if c["measurable_from_client"] else "NOT measurable from the client"
        lines.append(f"    - {c['cause']} [{tag}]: {c['evidence']}")
    return "\n".join(lines)
