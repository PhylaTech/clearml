import json
from datetime import datetime, timedelta, timezone

import pytest

from clearml.cli.storage.cleanup import (
    Filters,
    GuardError,
    Plan,
    RemovalLog,
    check_guards,
    execute,
    select,
)
from clearml.cli.storage.client import ApiError, Client, WriteClient
from clearml.cli.storage.events import entity_file_urls, event_file_urls
from clearml.cli.storage.model import Item, Usage

NOW = datetime(2026, 12, 18, tzinfo=timezone.utc)
WHO = {"api_server": "http://h", "workspace": "W", "company_id": "c1", "user": "u"}


def _item(id, project="P/a", days=40, archived=True, kind="task", status="completed", hidden=False):
    return Item(kind, id, id, project, NOW - timedelta(days=days), archived, hidden, status=status)


ITEMS = [
    _item("old", days=100),
    _item("mid", days=40, project="P/b"),
    _item("new", days=2),
    _item("active", archived=False),
    _item("ds", kind="dataset", hidden=True),
    _item("pub", status="published"),
    _item("mdl", kind="model"),
]
USAGES = [
    Usage("old", "metrics", "scalars", "elasticsearch", 10, 1000),
    Usage("old", "metrics", "logs", "elasticsearch", 5, 300),
    Usage("old", "storage", "artifacts", "hosted", 1, 5000, "exact"),
    Usage("mid", "metrics", "scalars", "elasticsearch", 10, 50),
    Usage("new", "metrics", "logs", "elasticsearch", 5, 200),
    Usage("active", "metrics", "scalars", "elasticsearch", 10, 9000),
    Usage("ds", "storage", "artifacts", "hosted", 1, 7000, "exact"),
    Usage("pub", "metrics", "scalars", "elasticsearch", 10, 100),
    Usage("mdl", "storage", "models", "hosted", 1, 99999, "exact"),
]


def ids(f, action="delete"):
    return [p.id for p in select(ITEMS, USAGES, f, action, NOW)]


def test_select_defaults_archived_tasks_only_sorted_by_size():
    # published tasks stay in the plan (flagged) so execute can refuse them with a reason
    assert ids(Filters()) == ["old", "new", "pub", "mid"]


def test_select_age_project_size_kind():
    assert ids(Filters(older_than_days=50)) == ["old"]
    assert ids(Filters(project="P/b")) == ["mid"]
    assert ids(Filters(min_bytes=1000)) == ["old"]
    assert ids(Filters(kinds=("dataset",))) == ["ds"]
    assert ids(Filters(archived="any", kinds=("task",), older_than_days=0, min_bytes=9000)) == ["active"]
    assert ids(Filters(kinds=("dataset",), hidden="no")) == []


def test_select_models_are_never_selected():
    assert "mdl" not in ids(Filters(kinds=("task", "dataset", "model"), archived="any"))


def test_select_trim_logs_needs_log_events_and_uses_log_bytes():
    got = select(ITEMS, USAGES, Filters(), "trim-logs", NOW)
    assert [(p.id, p.est_bytes, p.log_events) for p in got] == [("old", 300, 5), ("new", 200, 5)]


def test_plan_round_trip(tmp_path):
    plan = Plan(WHO, "delete", {"archived": "yes"}, 0, select(ITEMS, USAGES, Filters(), "delete", NOW))
    path = str(tmp_path / "p.json")
    plan.dump(path)
    back = Plan.load(path)
    assert back.items == plan.items and back.workspace == WHO and back.total_bytes == plan.total_bytes
    raw = open(path).read().lower()
    assert "secret" not in raw and "access_key" not in raw


def test_plan_version_checked(tmp_path):
    path = tmp_path / "p.json"
    path.write_text(json.dumps({"version": 99}))
    with pytest.raises(GuardError):
        Plan.load(str(path))


def test_guards():
    plan = Plan(WHO, "delete", {}, 0, [])
    check_guards(plan, WHO, "W")
    with pytest.raises(GuardError, match="required"):
        check_guards(plan, WHO, None)
    with pytest.raises(GuardError, match="does not match"):
        check_guards(plan, WHO, "other")
    with pytest.raises(GuardError, match="api_server"):
        check_guards(plan, {**WHO, "api_server": "http://elsewhere"}, "W")
    with pytest.raises(GuardError, match="company_id"):
        check_guards(plan, {**WHO, "company_id": "c2"}, "W")


def test_clients_enforce_allow_lists():
    with pytest.raises(ApiError):
        Client(session=object()).call("tasks", "delete", task="x")
    with pytest.raises(ApiError):
        WriteClient(session=object()).call("tasks", "update", task="x")
    with pytest.raises(ApiError):
        WriteClient(session=object()).call("projects", "delete", project="x")


class FakeRead:
    """events: entity id -> {event_type: [events]}; models_left: ids models.get_all_ex still finds."""

    def __init__(self, tasks, events=None, fail_events=False, models_left=()):
        self.tasks, self.events, self.fail_events, self.models_left = tasks, events or {}, fail_events, models_left

    def call(self, service, action, **body):
        if service == "events":
            if self.fail_events:
                raise ApiError("events down")
            found = self.events.get(body["task"], {}).get(body["event_type"], [])
            return {"events": found, "scroll_id": "s"}  # like the server, the same events on every scroll
        if service == "models":
            return {"models": [{"id": m} for m in body["id"] if m in self.models_left]}
        return {"tasks": [t for t in self.tasks if t["id"] in body["id"]]}


def debug(url):
    return {"url": url}


def plot(*sources):
    return {"plot_str": json.dumps({"layout": {"images": [{"source": u} for u in sources]}})}


class FakeWrite:
    def __init__(self, urls=None, fail=()):
        self.calls, self.urls, self.fail = [], urls or {}, set(fail)

    def call(self, service, action, **body):
        self.calls.append((service, action, body["task"]))
        if body["task"] in self.fail:
            raise ApiError("boom")
        if action == "clear_task_log":
            return {"deleted": 4}
        return {"deleted": True, "urls": {"artifact_urls": self.urls.get(body["task"], [])}}


def _current(item, **over):
    return {
        "id": item.id,
        "last_update": item.last_update.isoformat(),
        "system_tags": ["archived"],
        "status": item.status,
        **over,
    }


def _plan(action="delete", archived="yes"):
    chosen = select(ITEMS, USAGES, Filters(), action, NOW)
    return Plan(WHO, action, {"archived": archived}, 0, chosen)


def _lines(path):
    return [json.loads(line) for line in open(path)]


def test_execute_records_every_outcome_and_survives_failures(tmp_path):
    plan = _plan()
    by_id = {i.id: i for i in ITEMS}
    current = [
        _current(by_id["old"]),
        _current(by_id["mid"], last_update=(NOW + timedelta(days=1)).isoformat()),  # changed since plan
        _current(by_id["pub"], status="published"),
        # "new" is missing: already gone
    ]
    write = FakeWrite(urls={"old": ["https://f/a", "https://f/b", "https://f/c"]})

    def delete_file(uri):
        if uri.endswith("b"):
            raise OSError("unreachable")
        return not uri.endswith("c")

    log = RemovalLog(str(tmp_path / "log.jsonl"))
    summary = execute(plan, FakeRead(current), write, log, delete_file=delete_file, is_fileserver=lambda u: True)
    log.close()
    assert summary["outcomes"] == {"deleted": 1, "skipped": 3}
    assert [c[2] for c in write.calls] == ["old"]
    lines = _lines(log.path)
    items = {x["id"]: x for x in lines if x["type"] == "item"}
    assert items["old"]["outcome"] == "deleted" and items["old"]["files"] == 3 and items["old"]["files_failed"] == 2
    assert items["mid"]["reason"] == "changed since plan (last_update moved)"
    assert items["pub"]["reason"].startswith("published task")
    assert items["new"]["reason"] == "already gone"
    files = {x["uri"]: x for x in lines if x["type"] == "file"}
    assert files["https://f/a"]["outcome"] == "deleted"
    assert "unreachable" in files["https://f/b"]["error"] and files["https://f/c"]["outcome"] == "failed"
    assert set(items) == {p.id for p in plan.items}


def test_execute_deletes_event_files_of_the_task_and_its_output_models(tmp_path):
    plan = _plan()
    by_id = {i.id: i for i in ITEMS}
    current = [_current(by_id["old"], models={"output": [{"model": {"id": "m1"}}, {"model": "m2"}]})]
    events = {
        "old": {"training_debug_image": [debug("https://f/img0"), debug("https://other/img1")], "plot": [plot("https://f/p0")]},
        "m1": {"training_debug_image": [debug("https://f/model-img")], "plot": [plot("https://f/model-plot", "data:image/png;base64,AA")]},
        "m2": {"training_debug_image": [debug("https://f/kept-model-img")]},
    }  # fmt: skip
    write = FakeWrite(urls={"old": ["https://f/artifact"]})
    read = FakeRead(current, events, models_left=["m2"])  # m2 is still used elsewhere and survives
    deleted = []
    log = RemovalLog(str(tmp_path / "log.jsonl"))
    execute(
        plan, read, write, log,
        delete_file=lambda u: deleted.append(u) or True, is_fileserver=lambda u: u.startswith("https://f/"),
    )  # fmt: skip
    log.close()
    assert sorted(deleted) == sorted(
        ["https://f/artifact", "https://f/img0", "https://f/p0", "https://f/model-img", "https://f/model-plot"]
    )
    lines = _lines(log.path)
    assert sorted(x["uri"] for x in lines if x["type"] == "file" and x["outcome"] == "deleted") == sorted(deleted)
    skipped = [x for x in lines if x["type"] == "file" and x["outcome"] == "skipped"]
    assert [x["uri"] for x in skipped] == ["https://other/img1"]
    assert skipped[0]["reason"] == "outside the workspace file server"
    assert next(x for x in lines if x["type"] == "item" and x["id"] == "old")["files"] == 5


def test_execute_does_not_delete_task_when_event_files_cannot_be_listed(tmp_path):
    plan = _plan()
    by_id = {i.id: i for i in ITEMS}
    write = FakeWrite()
    log = RemovalLog(str(tmp_path / "log.jsonl"))
    summary = execute(plan, FakeRead([_current(by_id["old"])], fail_events=True), write, log, delete_file=lambda u: True)
    log.close()
    assert write.calls == [] and summary["outcomes"] == {"failed": 1, "skipped": 3}
    assert "event files" in next(x for x in _lines(log.path) if x["id"] == "old")["error"]


def test_entity_file_urls_pages_until_a_short_or_repeated_page():
    class Paged:
        def __init__(self):
            self.pages = [[debug("https://f/0"), debug("https://f/1")], [debug("https://f/2")]]

        def call(self, service, action, **body):
            return {"events": self.pages.pop(0) if body["event_type"] == "training_debug_image" else [], "scroll_id": "s"}

    assert entity_file_urls(Paged(), "t", batch_size=2) == ["https://f/0", "https://f/1", "https://f/2"]
    same = [debug("https://f/a"), debug("https://f/b")]
    assert entity_file_urls(FakeRead([], {"t": {"plot": same}}), "t", batch_size=2) == ["https://f/a", "https://f/b"]  # stops, does not loop


def test_event_file_urls_reads_debug_urls_and_plot_image_sources_only():
    assert event_file_urls({"url": "https://f/a.jpg"}) == ["https://f/a.jpg"]
    assert event_file_urls(plot("https://f/p.jpg", "data:image/png;base64,AA")) == ["https://f/p.jpg"]
    assert event_file_urls({"plot_str": "not json"}) == [] and event_file_urls({}) == []


def test_select_counts_only_file_server_storage_as_freed():
    usages = [
        Usage("old", "storage", "artifacts", "hosted", 1, 700),
        Usage("old", "storage", "artifacts", "bucket", 1, 9000),
    ]
    old = next(p for p in select(ITEMS, usages, Filters(), "delete", NOW) if p.id == "old")
    assert old.est_storage_bytes == 700


def test_execute_leaves_bucket_files_and_logs_them_as_skipped(tmp_path):
    plan = _plan()
    by_id = {i.id: i for i in ITEMS}
    write = FakeWrite(urls={"old": ["https://f/a", "s3://bucket/b"]})
    deleted = []
    log = RemovalLog(str(tmp_path / "log.jsonl"))
    execute(
        plan, FakeRead([_current(by_id["old"])]), write, log,
        delete_file=lambda u: deleted.append(u) or True, is_fileserver=lambda u: u.startswith("https://f/"),
    )  # fmt: skip
    log.close()
    assert deleted == ["https://f/a"]
    outcomes = {x["uri"]: x["outcome"] for x in _lines(log.path) if x["type"] == "file"}
    assert outcomes == {"https://f/a": "deleted", "s3://bucket/b": "skipped"}


def test_select_counts_output_models_toward_the_task():
    usages = [Usage("old", "metrics", "scalars", "elasticsearch", 1, 100), Usage("m1", "storage", "models", "hosted", 1, 5000)]
    out = select(ITEMS, usages, Filters(), "delete", NOW, output_models={"old": ["m1"]})
    old = next(p for p in out if p.id == "old")
    assert (old.est_metrics_bytes, old.est_storage_bytes, old.est_bytes) == (100, 5000, 5100)


def test_ctrl_c_finishes_the_item_in_progress_and_does_not_start_the_next(tmp_path):
    import os
    import signal

    plan = _plan()
    by_id = {i.id: i for i in ITEMS}
    current = [_current(by_id[i], status=by_id[i].status) for i in ("old", "mid", "pub", "new")]
    write = FakeWrite(urls={plan.items[0].id: ["https://f/a", "https://f/b"]})
    deleted = []

    def delete_file(uri):
        if not deleted:
            os.kill(os.getpid(), signal.SIGINT)  # Ctrl-C arrives while the first task's files are being removed
        deleted.append(uri)
        return True

    log = RemovalLog(str(tmp_path / "log.jsonl"))
    summary = execute(
        plan, FakeRead(current), write, log, allow_published=True, delete_file=delete_file, is_fileserver=lambda u: True
    )
    log.close()
    assert deleted == ["https://f/a", "https://f/b"]  # the task in progress lost no file
    assert summary["outcomes"] == {"deleted": 1, "not started": len(plan.items) - 1}
    lines = _lines(log.path)
    assert [x["outcome"] for x in lines if x["type"] == "item"] == ["deleted"]
    assert lines[-1] == {**lines[-1], "type": "run", "outcome": "interrupted", "not_started": len(plan.items) - 1}
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler  # handler restored


def test_execute_allow_published_and_task_failure_continues(tmp_path):
    plan = _plan()
    by_id = {i.id: i for i in ITEMS}
    current = [_current(by_id[i], status=by_id[i].status) for i in ("old", "mid", "pub", "new")]
    write = FakeWrite(fail={"old"})
    log = RemovalLog(str(tmp_path / "log.jsonl"))
    summary = execute(plan, FakeRead(current), write, log, allow_published=True, delete_file=lambda u: True)
    log.close()
    assert summary["outcomes"] == {"failed": 1, "deleted": 3}
    assert {c[2] for c in write.calls} == {"old", "mid", "pub", "new"}


def test_execute_skips_edited_item(tmp_path):
    plan = _plan()
    old = ITEMS[0]
    log = RemovalLog(str(tmp_path / "log.jsonl"))
    summary = execute(plan, FakeRead([_current(old, last_change="2026-12-18T00:00:00+00:00")]), FakeWrite(), log)
    log.close()
    assert "deleted" not in summary["outcomes"]
    assert any(x.get("reason") == "changed since plan (task was edited)" for x in map(json.loads, open(log.path)))


def test_execute_skips_running_task(tmp_path):
    plan = _plan()
    log = RemovalLog(str(tmp_path / "log.jsonl"))
    summary = execute(plan, FakeRead([_current(ITEMS[0], status="in_progress")]), FakeWrite(), log)
    log.close()
    assert "deleted" not in summary["outcomes"]
    assert any("running" in x.get("reason", "") for x in map(json.loads, open(log.path)))


def test_execute_skips_when_archived_filter_no_longer_true(tmp_path):
    plan = _plan()
    old = ITEMS[0]
    log = RemovalLog(str(tmp_path / "log.jsonl"))
    summary = execute(plan, FakeRead([_current(old, system_tags=[])]), FakeWrite(), log)
    log.close()
    assert summary["outcomes"]["skipped"] == len(plan.items)
    assert any(x.get("reason") == "no longer archived" for x in _lines(log.path))


def test_execute_trim_logs(tmp_path):
    plan = _plan("trim-logs")
    by_id = {i.id: i for i in ITEMS}
    write = FakeWrite()
    log = RemovalLog(str(tmp_path / "log.jsonl"))
    summary = execute(plan, FakeRead([_current(by_id["old"]), _current(by_id["new"])]), write, log)
    log.close()
    assert summary["outcomes"] == {"trimmed": 2}
    assert all(c[:2] == ("events", "clear_task_log") for c in write.calls)
    assert _lines(log.path)[0]["deleted_events"] == 4


def test_removal_log_refuses_existing_file(tmp_path):
    path = str(tmp_path / "log.jsonl")
    RemovalLog(path).close()
    with pytest.raises(FileExistsError):
        RemovalLog(path)


def test_cleanup_dry_run_measures_only_the_project_filter(monkeypatch, tmp_path):
    from clearml.cli.storage import __main__ as cli_main

    seen = {}

    def fake_estimate(client, who, args, *rest, **kw):
        seen["filter"] = args.project_filter
        return type("I", (), {"output_models": {}})(), type("E", (), {"unmeasured": {}})(), [], []

    monkeypatch.setattr(cli_main, "_estimate", fake_estimate)
    args = cli_main.build_parser().parse_args(["cleanup", "--project", "scratch/*", "--plan-out", str(tmp_path / "p.json")])
    cli_main.run_cleanup(type("C", (), {"host": "http://localhost:8008"})(), WHO, args)
    assert seen["filter"] == "scratch/*"
