from datetime import datetime, timezone

import pytest
import requests

from clearml.cli.storage import __main__ as cli
from clearml.cli.storage import client as api
from clearml.cli.storage.client import ApiError, Client, WriteClient
from clearml.cli.storage.estimate import Estimator
from clearml.cli.storage.model import Item
from types import SimpleNamespace


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(api, "_sleep", lambda s: None)


class Resp:
    def __init__(self, status=200, data=None):
        self.status_code = status
        self._data = data or {}

    def json(self):
        return {"meta": {"result_code": 200}, "data": self._data}


class Script:
    """Session stub that plays back a list of outcomes: an exception to raise or a Resp to return."""

    host = "http://h"

    def __init__(self, *outcomes):
        self.outcomes, self.sent = list(outcomes), 0

    def send_request(self, service, action, method="post", json=None):
        self.sent += 1
        out = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if isinstance(out, Exception):
            raise out
        return out


READ_TIMEOUT = requests.exceptions.ReadTimeout("read timed out")


def test_read_retries_timeouts_then_succeeds():
    s = Script(READ_TIMEOUT, requests.exceptions.ConnectionError("reset"), Resp(503), Resp(data={"ok": 1}))
    assert Client(session=s).call("tasks", "get_all_ex") == {"ok": 1}
    assert s.sent == 4


def test_read_gives_up_with_one_line_error_naming_the_call():
    s = Script(READ_TIMEOUT)
    with pytest.raises(ApiError, match=r"tasks\.get_all_ex task=abcdef12: gave up after 6 attempts \(ReadTimeout\)"):
        Client(session=s).call("tasks", "get_all_ex", task="abcdef12" + "0" * 24)
    assert s.sent == 6


def test_read_gives_up_on_persistent_503():
    with pytest.raises(ApiError, match="gave up after 6 attempts .HTTP 503"):
        Client(session=Script(Resp(503))).call("events", "get_task_events")


def test_timeout_setting_is_applied_to_the_session_instance():
    s = Script(Resp())
    Client(session=s, timeout=45)
    assert s._session_timeout == (10.0, 45) and s._session_initial_timeout == (3.0, 45)


def test_delete_is_not_retried_after_an_ambiguous_failure():
    for outcome in (READ_TIMEOUT, Resp(503), Resp(504)):
        s = Script(outcome)
        with pytest.raises(ApiError, match="outcome unknown and not retried"):
            WriteClient(session=s).call("tasks", "delete", task="t1")
        assert s.sent == 1  # never re-sent


def test_delete_is_retried_when_refused_with_429_before_running():
    s = Script(Resp(429), Resp(data={"deleted": 1}))
    assert WriteClient(session=s).call("tasks", "delete", task="t1") == {"deleted": 1}
    assert s.sent == 2


def test_idempotent_writes_are_retried():
    for action in ("edit_hyper_params",):
        s = Script(READ_TIMEOUT, Resp(data={"updated": 1}))
        assert WriteClient(session=s).call("tasks", action, task="t1") == {"updated": 1}
        assert s.sent == 2
    s = Script(Resp(502), Resp(data={"deleted": 5}))
    assert WriteClient(session=s).call("events", "clear_task_log", task="t1")["deleted"] == 5


def _item(n):
    return Item(
        kind="task", id=f"t{n}", name=f"n{n}", project="p", last_update=datetime(2026, 1, n + 1, tzinfo=timezone.utc),
        archived=False, hidden=False, status="completed",
    )  # fmt: skip


class FlakyClient:
    def call(self, service, action, **body):
        if body.get("task") == "t1":
            raise ApiError("events.get_task_events task=t1: gave up after 6 attempts (ReadTimeout)")
        return {"total": 0, "events": []}


def test_item_that_keeps_failing_is_recorded_unmeasured_and_run_continues(monkeypatch):
    monkeypatch.setattr("clearml.cli.storage.estimate.hosted_hosts", lambda: set())
    inv = SimpleNamespace(items=[_item(0), _item(1), _item(2)], artifacts={}, model_uris={})
    est = Estimator(FlakyClient())
    items, usages = est.run(inv)
    assert sorted(i.id for i in items) == ["t0", "t2"]  # the failed item is dropped from the measured set
    assert list(est.unmeasured) == ["t1"] and "gave up" in est.unmeasured["t1"]


def test_cli_prints_one_line_error_without_traceback(monkeypatch, capsys):
    def boom(*a, **k):
        raise ApiError("projects.get_all_ex: gave up after 6 attempts (ReadTimeout)")

    monkeypatch.setattr(cli, "Client", boom)
    assert cli.cli(["report"]) == 1
    err = capsys.readouterr().err
    assert err.strip() == "error: projects.get_all_ex: gave up after 6 attempts (ReadTimeout)"
