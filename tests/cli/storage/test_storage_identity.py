"""Regression: a user whose key acts in a different workspace than their home workspace (hosted shape)."""

import pytest

from clearml.cli.storage.client import Client
from clearml.cli.storage.inventory import Inventory


HOME = {"id": "home81", "name": "Home workspace", "tier": "free"}
ACTING = "acting0e"
COMPANIES = [{"id": ACTING, "name": "Acting Workspace", "tier": "paid"}]
CAP = 100  # the server returns at most this many rows per page whatever page_size asks for


class Resp:
    def __init__(self, data):
        self.status_code = 200
        self._data = data

    def json(self):
        return {"meta": {"result_code": 200}, "data": self._data}


class FakeSession:
    host = "https://api.example"

    def __init__(self, tasks):
        self.tasks = tasks
        self.token = "unused"

    def send_request(self, service, action, method="post", json=None):
        if (service, action) == ("users", "get_current_user"):
            return Resp({"user": {"name": "u", "role": "admin", "company": HOME, "companies": COMPANIES}})
        if (service, action) == ("projects", "get_all_ex"):
            if json["page"]:
                return Resp({"projects": []})
            return Resp({"projects": [
                {"id": "p1", "name": "prod", "company": {"id": ACTING}},
                {"id": "p2", "name": "examples", "company": {}},
                {"id": "p3", "name": "home-only", "company": {"id": HOME["id"]}},
            ]})  # fmt: skip
        if (service, action) == ("tasks", "get_all_ex"):
            page = json["page"]
            return Resp({"tasks": self.tasks[page * CAP:(page + 1) * CAP]})
        return Resp({})


def _client(tasks, monkeypatch):
    c = Client(session=FakeSession(tasks))
    monkeypatch.setattr(
        Client,
        "acting_identity",
        lambda self: {
            "company_id": ACTING,
            "identity_company": HOME["id"],
            "identity_name": HOME["name"],
            "tier": "paid",
        },
    )
    return c


def test_whoami_reports_acting_and_home(monkeypatch):
    who = _client([], monkeypatch).whoami()
    assert who["company_id"] == ACTING and who["workspace"] == "Acting Workspace"
    assert who["home_workspace"]["company_id"] == HOME["id"]
    assert who["tier"] == "paid"  # never the home company's free tier


def test_whoami_name_unknown_is_not_borrowed_from_home(monkeypatch):
    c = Client(session=FakeSession([]))
    monkeypatch.setattr(
        Client,
        "acting_identity",
        lambda self: {
            "company_id": "unlisted",
            "identity_company": HOME["id"],
            "identity_name": HOME["name"],
            "tier": None,
        },
    )
    assert HOME["name"] not in c.whoami()["workspace"]


def test_own_is_acting_company_and_public_is_shared(monkeypatch):
    tasks = [{"id": f"t{i}", "name": "n", "project": {"id": "p1"}, "company": {"id": ACTING}} for i in range(250)]
    tasks += [{"id": "pub", "name": "x", "company": {}}, {"id": "other", "name": "x", "company": {"id": HOME["id"]}}]
    inv = Inventory(_client(tasks, monkeypatch), ACTING)
    assert list(inv.projects) == ["p1"]
    assert len(inv.items) == 250  # pagination continues past short, capped pages
    assert inv.shared_excluded["tasks"] == 2 and inv.shared_excluded["projects"] == 2


@pytest.mark.parametrize("make", ["MissingConfigError", "LoginError", "ConnectionError"])
def test_main_prints_a_message_and_exits_1_for_expected_failures(monkeypatch, capsys, make):
    import requests

    from clearml.backend_api.session import session as sess
    from clearml.cli.storage import __main__ as cli_main

    exc = {"MissingConfigError": sess.MissingConfigError, "LoginError": sess.LoginError,
           "ConnectionError": requests.exceptions.ConnectionError}[make]  # fmt: skip

    def boom(argv=None):
        raise exc("no luck")

    monkeypatch.setattr(cli_main, "cli", boom)
    with pytest.raises(SystemExit) as ex:
        cli_main.main()
    assert ex.value.code == 1
    assert "Error: no luck" in capsys.readouterr().err


def test_main_lets_unexpected_exceptions_show_their_traceback(monkeypatch):
    from clearml.cli.storage import __main__ as cli_main

    def boom(argv=None):
        raise KeyError("a bug")

    monkeypatch.setattr(cli_main, "cli", boom)
    with pytest.raises(KeyError):
        cli_main.main()
