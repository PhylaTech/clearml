import pytest

from clearml.cli.storage.model import Item, Usage
from clearml.cli.storage.residual import render_residual, residual
from clearml.cli.storage.units import human, parse_size


META = {"limited": False, "measured_items": 2, "counts_total_items": 2, "shared_excluded": {"tasks": 3}}


@pytest.mark.parametrize(
    "text,expected",
    [("42GB", 42 * 10**9), ("42 GiB", 42 * 2**30), ("1500", 1500), ("1.5 mb", 1_500_000), ("2TiB", 2 * 2**40)],
)
def test_parse_size(text, expected):
    assert parse_size(text) == expected


@pytest.mark.parametrize("bad", ["", "GB", "12 parsecs", "-5GB"])
def test_parse_size_rejects(bad):
    with pytest.raises(ValueError):
        parse_size(bad)


def test_human_is_decimal():
    assert human(42 * 10**9) == "42.00 GB"


def _data():
    items = [Item("task", "a", "a", "P", None, archived=True), Item("task", "b", "b", "P", None, hidden=True)]
    usages = [
        Usage("a", "metrics", "scalars", "elasticsearch", 10, 3_000),
        Usage("b", "metrics", "logs", "elasticsearch", 5, 1_000),
    ]
    return items, usages


def test_residual_numbers_and_causes():
    items, usages = _data()
    r = residual(10_000, items, usages, META)
    assert (r["explained_bytes"], r["residual_bytes"]) == (4_000, 6_000)
    assert r["explained_share"] == pytest.approx(0.4)
    causes = {c["cause"]: c["measurable_from_client"] for c in r["likely_causes"]}
    assert causes["archived tasks still hold events"] is True
    assert causes["shared public examples"] is True
    assert causes["orphaned events"] is False
    assert causes["deleted events not yet merged away"] is False
    assert causes["index overhead and replicas"] is False


def test_residual_negative_when_estimate_exceeds_billed():
    items, usages = _data()
    r = residual(1_000, items, usages, META)
    assert r["residual_bytes"] == -3_000 and "exceeds" in r["note"]


def test_render_residual_text():
    items, usages = _data()
    text = render_residual(residual(10_000, items, usages, META))
    assert "40.0% of billed" in text and "NOT measurable from the client" in text and "decimal" in text
