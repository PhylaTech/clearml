import json
from datetime import datetime, timedelta, timezone

import pytest

from clearml.cli.storage.calibration import FACTORS
from clearml.cli.storage.client import ApiError, Client
from clearml.cli.storage.estimate import Estimator, classify_uri, mean_size_estimate
from clearml.cli.storage.model import Item, Usage
from clearml.cli.storage.report import age_bucket, build_report, group, render_table, totals
from clearml.cli.storage.units import human


NOW = datetime(2026, 12, 18, tzinfo=timezone.utc)
HOSTS = {"files.clear.ml"}


def test_mean_size_estimate():
    assert mean_size_estimate(100, [10, 30]) == 2000
    assert mean_size_estimate(0, [10]) == 0
    assert mean_size_estimate(50, []) == 0


@pytest.mark.parametrize(
    "uri,expected",
    [
        ("https://files.clear.ml/proj/a.zip", "hosted"),
        ("https://other.example.com/a", "bucket"),
        ("s3://b/k", "bucket"),
        ("gs://b/k", "bucket"),
        ("azure://acct/c/b", "bucket"),
        ("file:///tmp/x", "local"),
        (None, "unknown"),
    ],
)
def test_classify_uri(uri, expected):
    assert classify_uri(uri, HOSTS) == expected


@pytest.mark.parametrize(
    "days,label", [(0, "<7d"), (10, "7-30d"), (45, "30-90d"), (200, "90-365d"), (400, ">1y"), (None, "unknown")]
)
def test_age_bucket(days, label):
    assert age_bucket(days) == label


def _items():
    return [
        Item("task", "t1", "train", "A", NOW - timedelta(days=2)),
        Item("task", "t2", "old", "B", NOW - timedelta(days=400), archived=True),
        Item("dataset", "d1", "ds", "B", NOW - timedelta(days=40), hidden=True),
    ]


def _usages():
    return [
        Usage("t1", "metrics", "scalars", "elasticsearch", 10, 1000),
        Usage("t1", "storage", "artifacts", "hosted", 1, 5000, "exact"),
        Usage("t2", "metrics", "logs", "elasticsearch", 5, 300),
        Usage("d1", "storage", "artifacts", "bucket", 2, 700, "exact", unsized=1),
    ]


def test_group_by_project_sums_and_sorts():
    rows = group(_items(), _usages(), "project", NOW)
    assert [r["key"] for r in rows] == ["A", "B"]
    a = rows[0]
    assert (a["metrics_bytes"], a["storage_bytes"], a["events"], a["files"]) == (1000, 5000, 10, 1)
    assert rows[1]["unsized_files"] == 1 and rows[1]["items"] == 2


def test_group_flags_and_age():
    arch = {r["key"]: r for r in group(_items(), _usages(), "archived", NOW)}
    assert arch["archived"]["metrics_bytes"] == 300 and arch["active"]["storage_bytes"] == 5700
    hid = {r["key"]: r for r in group(_items(), _usages(), "hidden", NOW)}
    assert hid["hidden"]["storage_bytes"] == 700
    ages = {r["key"] for r in group(_items(), _usages(), "age", NOW)}
    assert ages == {"<7d", ">1y", "30-90d"}


def test_report_totals_and_table():
    meta = {
        "workspace": {"workspace": "W", "tier": "free", "user": "u"}, "counts": {}, "measured_items": 3,
        "counts_total_items": 3, "limited": False, "shared_excluded": {}, "method": "m",
    }  # fmt: skip
    rep = build_report(meta, _items(), _usages(), NOW)
    assert rep["totals"]["metrics_bytes"] == 1300
    assert rep["totals"]["storage_by_location"] == {"hosted": 5000, "bucket": 700}
    assert "By project" in render_table(rep, top=5)
    assert "Inventory in scope:" in render_table(rep, top=5)
    rep["meta"]["project_filter"] = "A*"
    assert "Inventory in scope (A*):" in render_table(rep, top=5)


def test_inventory_counts_follow_the_items_in_scope():
    from clearml.cli.storage.inventory import Inventory

    inv = Inventory.__new__(Inventory)
    inv.projects = {"p1": "A", "p2": "B", "p3": "C"}  # three projects in the workspace
    inv.items = [i for i in _items() if i.project == "A"]
    assert inv.counts()["projects"] == 1  # only the project holding scanned items


def test_human():
    assert human(512) == "512 B" and human(2000) == "2.00 KB"


def test_read_only_guard():
    with pytest.raises(ApiError):
        Client(session=object()).call("tasks", "delete", task="x")
    with pytest.raises(ApiError):
        Client(session=object()).call("tasks", "update", task="x")


class FakeClient:
    def __init__(self):
        self.calls = []

    def call(self, service, action, **body):
        self.calls.append((service, action, body.get("event_type")))
        if body.get("event_type") == "training_stats_scalar":
            return {"total": 100, "events": [{"a": "x" * 10}, {"a": "x" * 20}]}
        return {"total": 0, "events": []}


def test_event_usage_estimates_from_sample(monkeypatch):
    monkeypatch.setattr("clearml.cli.storage.estimate.hosted_hosts", lambda: HOSTS)
    per_event = (len('{"a":"' + "x" * 10 + '"}') + len('{"a":"' + "x" * 20 + '"}')) / 2
    (raw,) = Estimator(FakeClient(), calibrate=False).event_usage("t", False)
    expected = round(100 * per_event)
    assert (raw.type, raw.count, raw.bytes, raw.wire_bytes) == ("scalars", 100, expected, expected)
    (cal,) = Estimator(FakeClient()).event_usage("t", False)
    assert cal.wire_bytes == raw.wire_bytes and cal.bytes == round(raw.wire_bytes * FACTORS["scalars"])


def test_artifact_usage_splits_locations(monkeypatch):
    monkeypatch.setattr("clearml.cli.storage.estimate.hosted_hosts", lambda: HOSTS)
    est = Estimator(FakeClient())
    arts = [
        {"uri": "https://files.clear.ml/a", "content_size": 10},
        {"uri": "https://files.clear.ml/b", "content_size": 5},
        {"uri": "s3://b/c", "content_size": None},
    ]
    out = {u.location: u for u in est.artifact_usage("t", arts)}
    assert out["hosted"].bytes == 15 and out["hosted"].count == 2
    assert out["bucket"].unsized == 1 and out["bucket"].bytes == 0


def test_publish_payload_and_properties():
    from datetime import datetime, timezone

    from clearml.cli.storage.publish import PROP_NAMES, TOOL_TAG, property_plan, property_values

    now = datetime.now(timezone.utc)
    items = [
        Item(
            kind="task",
            id="t1",
            name="a",
            project="p",
            last_update=now,
            archived=False,
            hidden=False,
            status="completed",
        ),
        Item(
            kind="task",
            id="t2",
            name="b",
            project="p",
            last_update=now,
            archived=False,
            hidden=False,
            status="published",
        ),
        Item(kind="model", id="m1", name="m", project="p", last_update=now, archived=False, hidden=False, status=""),
    ]
    usages = [
        Usage(item_id="t1", category="metrics", type="scalars", location="", count=10, bytes=2_500_000),
        Usage(item_id="t1", category="storage", type="artifacts", location="hosted", count=2, bytes=7_500_000),
        Usage(item_id="t2", category="storage", type="artifacts", location="hosted", count=1, bytes=1),
        Usage(item_id="m1", category="storage", type="models", location="bucket", count=1, bytes=5),
    ]
    plan = property_plan(items, usages)
    assert set(plan) == {"t1"}  # models have no properties, published tasks cannot be edited
    assert plan["t1"]["mb_total"] == "10.000"
    assert plan["t1"]["file_count"] == "2"
    vals = property_values(1_000_000, 0, 0, "2026-01-01")
    assert vals["mb_metrics"] == "1.000" and TOOL_TAG
    assert tuple(vals) == PROP_NAMES


def test_publish_payload_totals_match_report():
    from clearml.cli.storage.publish import build_payload

    meta = {
        "workspace": {"workspace": "W", "tier": "free", "user": "u"}, "counts": {"tasks": 3}, "measured_items": 3,
        "counts_total_items": 3, "limited": False, "shared_excluded": {}, "method": "m",
    }  # fmt: skip
    rep = build_report(meta, _items(), _usages(), NOW)
    pay = build_payload(rep, _items(), _usages(), "http://web", top=2, run=4)
    scal = {(t, s): v for t, s, v in pay["scalars"]}
    t = rep["totals"]
    assert scal[("Totals (MB)", "metrics")] == round(t["metrics_bytes"] / 1e6, 3)
    assert scal[("Totals (MB)", "total")] == round((t["metrics_bytes"] + t["storage_bytes"]) / 1e6, 3)
    titles = [x for x, _ in pay["plots"]]
    assert "Usage by age (last update)" in titles and "Archived vs active" in titles
    top = dict(pay["tables"])["Largest items"]
    assert len(top) == 3 and top[0][2] == "Total MB" and top[1][2] >= top[2][2]
    assert pay["config"]["run"] == 4
    causes = dict(pay["tables"])[
        "Likely causes of the residual"
    ]  # always present: never stale from an older --billed run
    assert causes[0] == ["Cause", "Measurable from the client", "Evidence"] and len(causes) > 3  # listed without --billed too
    titles = [x for x, _ in pay["plots"] + pay["tables"]]
    assert "Largest items" in titles and not any(t[:3] == "Top" for t in titles)  # titles do not depend on the data
    assert not any("height" in f["layout"] for _, f in pay["plots"])  # the UI sizes every card by the tallest one


def test_plot_image_files_are_counted_from_sampled_plot_events():
    est = Estimator(None)
    est.file_size = lambda uri: 1000
    with_image = {"plot_str": json.dumps({"layout": {"images": [{"source": "http://files/p.jpg"}]}})}
    events = [with_image, {"plot_str": json.dumps({"data": []})}]  # half of the plots carry one image
    usage = est._event_files("t", "plot_files", 100, events)
    assert (usage.type, usage.count, usage.bytes) == ("plot_files", 50, 50_000)
    assert est._event_files("t", "plot_files", 100, [{"plot_str": "{}"}]) is None


def test_files_whose_size_cannot_be_read_are_counted_as_unsized():
    est = Estimator(None)
    est.file_size = lambda uri: None
    model = est.model_file_usage("m", "s3://bucket/w.bin")
    assert (model.bytes, model.method, model.unsized) == (0, "unsized", 1)
    files = est._event_files("t", "debug_files", 7, [{"url": "s3://bucket/a.jpg"}])
    assert (files.bytes, files.method, files.unsized) == (0, "unsized", 7)


def test_bar_charts_shorten_long_labels_and_have_no_y_axis_title_to_collide_with_them():
    from clearml.cli.storage.publish import _bars

    long = "a/" * 40 + "tail"
    rows = [{"key": long, "metrics_bytes": 1, "storage_bytes": 2}, {"key": "short", "metrics_bytes": 1, "storage_bytes": 1}]
    fig = _bars("t", "", "Project", rows, horizontal=True)
    labels = fig["data"][0]["y"]
    assert labels[0].endswith("tail") and len(labels[0]) <= 40 and labels[1] == "short"
    assert fig["data"][0]["customdata"][0] == long  # hover keeps the full name
    assert "title" not in fig["layout"]["yaxis"] and fig["layout"]["yaxis"]["automargin"]


class _LogClient:
    """Fake server with `n` log lines, `per_ms` lines to a millisecond. get_task_log caps its total at 10000 and treats
    from_timestamp as exclusive; get_task_events(event_type=log) is exact, or fails like the hosted server does."""

    def __init__(self, n, per_ms=1, events_endpoint=True):
        self.lines = [{"timestamp": 1000 + i // per_ms, "msg": str(i)} for i in range(n)]
        self.events_endpoint = events_endpoint
        self.calls = []

    def call(self, service, action, **body):
        from clearml.cli.storage.client import ApiError

        self.calls.append(action + ":" + str(body.get("event_type", "")))
        if action == "get_task_events":
            if body["event_type"] == "log" and not self.events_endpoint:
                raise ApiError("events.get_task_events failed: 500 'iter'")
            return {"total": len(self.lines), "events": self.lines[: body["batch_size"]]}
        start = [e for e in self.lines if e["timestamp"] > body.get("from_timestamp", -1)]
        newest = body.get("navigate_earlier", True)
        page = start[-body["batch_size"]:] if newest else start[: body["batch_size"]]
        return {"total": min(len(start), 10000), "events": page}


def _logs(client):
    est = Estimator(client, workers=1)
    (usage,) = [u for u in est.event_usage("t", False) if u.type == "logs"]
    return usage


def test_log_count_is_exact_beyond_the_server_total_cap():
    usage = _logs(_LogClient(60000))
    assert (usage.count, usage.lower_bound) == (60000, False)  # the capped total said 10000


def test_log_count_by_paging_when_the_exact_endpoint_is_missing_even_with_many_lines_per_millisecond():
    client = _LogClient(45000, per_ms=7, events_endpoint=False)
    usage = _logs(client)
    assert (usage.count, usage.lower_bound) == (45000, False)
    assert len([c for c in client.calls if c.startswith("get_task_log")]) > 4  # it paged


def test_log_count_is_marked_as_a_lower_bound_when_paging_cannot_finish(monkeypatch):
    from clearml.cli.storage import estimate

    monkeypatch.setattr(estimate, "MAX_LOG_PAGES", 2)
    usage = _logs(_LogClient(45000, events_endpoint=False))
    assert usage.lower_bound and usage.count == 19999  # two pages, counted exactly so far
    rep = totals([usage])
    assert rep["lower_bound_counts"] == 1


def test_small_log_counts_stay_one_call_and_exact():
    client = _LogClient(500)
    usage = _logs(client)
    assert (usage.count, usage.lower_bound) == (500, False)
    assert "get_task_events:log" not in client.calls  # no extra call below the cap


def test_log_sample_is_spread_over_the_log_not_taken_from_its_ends():
    import json

    client = _LogClient(5000)
    for i, line in enumerate(client.lines):  # long startup and shutdown output, short lines in between
        line["msg"] = "x" * (3000 if i < 10 or i >= 4990 else 100)
    true_mean = sum(len(json.dumps(e, separators=(",", ":"))) for e in client.lines) / len(client.lines)
    usage = _logs(client)
    assert abs(usage.wire_bytes / usage.count - true_mean) < 0.2 * true_mean  # head and tail pages would say ~3000
    assert len([c for c in client.calls if c.startswith("get_task_log")]) == 6  # head, tail probe, four slices


def test_log_sample_of_a_log_within_one_millisecond_still_works():
    usage = _logs(_LogClient(500, per_ms=1000))
    assert usage.count == 500 and usage.wire_bytes > 0


def test_files_on_an_unreachable_host_are_skipped_after_the_first_failure(monkeypatch):
    import socket

    from clearml.cli.storage import estimate

    asked = []
    monkeypatch.setattr(estimate.StorageManager, "get_file_size_bytes", lambda uri, silence_errors=False: asked.append(uri) or 7)

    def connect(address, timeout):
        if address[0] == "dead.example":
            raise ConnectionRefusedError("refused")
        return socket.socket()

    monkeypatch.setattr(estimate.socket, "create_connection", connect)
    est = Estimator(None)
    sizes = [est.file_size(f"http://dead.example:8081/{i}.png") for i in range(20)]
    assert sizes == [None] * 20 and asked == []  # one connection attempt, no size requests, no timeout per file
    assert est.skipped == {"dead.example:8081": 20} and "refused" in est._dead["dead.example:8081"]
    assert est.file_size("http://alive.example:8081/a.png") == 7 and asked == ["http://alive.example:8081/a.png"]

    # a bucket (no connection check): the first request that fails slowly writes the host off
    monkeypatch.setattr(estimate, "SLOW_FAILURE", -1)
    monkeypatch.setattr(estimate.StorageManager, "get_file_size_bytes", lambda uri, silence_errors=False: asked.append(uri))
    assert [est.file_size(f"s3://slow.example/{i}") for i in range(5)] == [None] * 5
    assert asked[-1] == "s3://slow.example/0" and est.skipped["slow.example"] == 4
