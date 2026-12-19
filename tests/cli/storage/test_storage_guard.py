import pytest

from clearml.cli.storage import __main__ as cli
from clearml.cli.storage.client import ApiError, WriteClient
from clearml.cli.storage.guard import (


    ScopeError,
    assert_live_in_scope,
    assert_plan_in_scope,
    is_local,
    under,
)

S = "scratch project"


def test_under_is_a_path_prefix_not_a_string_prefix():
    assert under(S, S) and under(f"{S}/a/.hidden", S)
    assert not under(f"{S}s/x", S) and not under("prod-project", S) and not under(f"x/{S}", S)


def test_plan_assertion_names_offenders():
    ok = assert_plan_in_scope([("a" * 32, f"{S}/a"), ("b" * 32, S)], S)
    assert "2 items" in ok
    with pytest.raises(ScopeError, match="1 of 2 items are outside"):
        assert_plan_in_scope([("a" * 32, f"{S}/a"), ("c" * 32, "prod-project/sub")], S)


class FakeRead:
    def __init__(self, task_projects):
        self.tp = task_projects

    def call(self, service, action, **body):
        if service == "projects":
            return {"projects": [{"id": "p1", "name": S}, {"id": "p2", "name": f"{S}/a"}]}
        return {"tasks": [{"id": t, "project": {"id": self.tp[t]}} for t in body["id"] if t in self.tp]}


def test_live_check_catches_a_task_moved_after_the_plan():
    assert "OK" in assert_live_in_scope(FakeRead({"t1": "p2"}), ["t1", "gone"], S)
    with pytest.raises(ScopeError, match="live outside"):
        assert_live_in_scope(FakeRead({"t1": "p2", "t2": "other"}), ["t1", "t2"], S)


def test_write_client_refuses_tasks_outside_vetted_set():
    w = WriteClient(session=object(), allowed_ids={"t1"})
    with pytest.raises(ApiError, match="outside the vetted set"):
        w.call("tasks", "delete", task="t2")
    with pytest.raises(ApiError, match="outside the vetted set"):
        w.call("tasks", "edit_hyper_params", task=None)


def test_is_local():
    assert is_local("http://localhost:18008") and is_local("http://127.0.0.1:8008")
    assert not is_local("https://api.clear.ml")


class HostedClient:
    host = "https://api.example"
    api_calls = 0


def _args(argv):
    return cli.build_parser().parse_args(argv)


def test_hosted_writes_need_scope_and_refuse_dangerous_flags(capsys):
    c = HostedClient()
    assert cli.run_report(c, {}, _args(["report", "--publish"])) == 2
    assert cli.run_report(c, {}, _args(["report", "--write-properties", "--only-under", S])) == 2  # no --project
    assert (
        cli.run_report(c, {}, _args(["report", "--publish", "--only-under", S, "--publish-project", "Storage usage"]))
        == 2
    )
    assert cli.run_report(c, {}, _args(["report", "--publish", "--only-under", S, "--include-shared"])) == 2
    assert cli.run_cleanup(c, {}, _args(["cleanup", "--execute", "--plan", "p.json", "--workspace", "w"])) == 2
    assert (
        cli.run_cleanup(
            c,
            {},
            _args(["cleanup", "--execute", "--plan", "p", "--workspace", "w", "--allow-published", "--only-under", S]),
        )
        == 2
    )
    err = capsys.readouterr().err
    assert "needs --only-under" in err and "not under" in err and "--allow-published on a non-local" in err
