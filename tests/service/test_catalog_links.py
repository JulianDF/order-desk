"""CATALOG_LINKS_FILE: approved accessories and substitutes the ERP does not supply, and
the clerk's "unlink accessory" action."""

import json
from pathlib import Path

import pytest
from desk_helpers import message, receive

from fakes import FakeExtractor, line
from order_desk.app import create_app
from order_desk.auth import ConfigError
from order_desk.config import Settings
from order_desk.extraction.base import Draft
from order_desk.service import actions, erp_sync
from order_desk.service.catalog_links import load_catalog_links, parse_catalog_links
from order_desk.service.deps import Blocked
from order_desk.service.views import request_detail
from order_desk.store import repo

EXAMPLE = Path(__file__).resolve().parents[2] / "catalog-links.example.json"
TEXT = "Two cartons of the 350 ml cups and matching lids"
LINKS = {"fits": {"CUP-350": ["LID-95"]}, "substitutes": {"LID-95": ["LID-95R"]}}


@pytest.fixture
def bare_erp(erp):
    """An ERP like Priority: no accessory or substitute lists at all."""
    for p in erp.products.values():
        p.fits, p.substitutes = (), ()
    return erp


def _draft():
    return FakeExtractor({TEXT: Draft([line("CUP-350", 2), line("LID-95", 2, for_line=0)])})


def test_example_file_is_valid_and_neutral():
    links = load_catalog_links(str(EXAMPLE))
    assert links.fits and links.substitutes
    assert all(sku.startswith("ITEM-") for sku in [*links.fits, *links.substitutes])


@pytest.mark.parametrize(
    "data",
    [[], {"fits": []}, {"fits": {"A": "B"}}, {"fits": {"A": [1]}}, {"other": {}}],
)
def test_malformed_links_are_refused(data):
    with pytest.raises(ValueError):
        parse_catalog_links(data)


def test_bad_file_stops_the_app_at_startup(tmp_path):
    bad = tmp_path / "links.json"
    bad.write_text("{not json", encoding="utf-8")
    settings = Settings(_env_file=None, data_dir=str(tmp_path), catalog_links_file=str(bad))
    with pytest.raises(ConfigError, match="CATALOG_LINKS_FILE"):
        create_app(settings)
    missing = Settings(_env_file=None, data_dir=str(tmp_path), catalog_links_file="nope.json")
    with pytest.raises(ConfigError, match="does not exist"):
        create_app(missing)


def test_without_links_an_accessory_line_is_blocked(make_deps, bare_erp):
    deps = make_deps(_draft())
    d = request_detail(deps, receive(deps, message(TEXT)))
    assert "Line 2: Does not fit the selected product" in d["checks"]


def test_links_are_merged_on_every_sync_and_unblock_accessories(make_deps, bare_erp):
    deps = make_deps(_draft())
    deps.catalog_links = parse_catalog_links(LINKS)
    erp_sync.sync_catalog(deps)
    erp_sync.sync_catalog(deps)  # a second sync replaces the catalog and keeps the links
    with deps.session() as s:
        found = repo.products(s, ["CUP-350", "LID-95"])
    assert found["CUP-350"].fits == ("LID-95",)
    assert found["LID-95"].substitutes == ("LID-95R",)
    d = request_detail(deps, receive(deps, message(TEXT)))
    assert not any("Does not fit" in x for x in d["checks"])
    assert d["lines"][1]["substitutes"][0]["sku"] == "LID-95R"  # the lid is short


def test_links_from_the_erp_are_not_overridden(make_deps, erp):
    deps = make_deps(_draft())
    deps.catalog_links = parse_catalog_links({"fits": {"CUP-350": ["NAP-W"]}})
    erp_sync.sync_catalog(deps)
    with deps.session() as s:
        assert repo.products(s, ["CUP-350"])["CUP-350"].fits == erp.products["CUP-350"].fits


def test_clerk_unlinks_an_accessory_line(make_deps, bare_erp):
    deps = make_deps(_draft())
    rid = receive(deps, message(TEXT))
    line_b = request_detail(deps, rid)["lines"][1]
    assert line_b["for_line"] == "a" and "unlink" in line_b["actions"]
    actions.unlink_line(deps, rid, "b")
    d = request_detail(deps, rid)
    assert d["lines"][1]["for_line"] is None and d["lines"][1]["reviewed"] is False
    assert not any("Does not fit" in x for x in d["checks"])
    assert "unlink" not in d["lines"][1]["actions"]
    with pytest.raises(Blocked, match="not an accessory"):
        actions.unlink_line(deps, rid, "b")
    actions.redraft(deps, rid)  # a re-draft keeps the clerk's decision
    assert request_detail(deps, rid)["lines"][1]["for_line"] is None


def test_unlink_endpoint(demo_env):
    d = demo_env.client.post("/api/requests/K-1042/lines/b/unlink").json()
    assert d["lines"][1]["for_line"] is None
    r = demo_env.client.post("/api/requests/K-1042/lines/b/unlink")
    assert r.status_code == 409


def test_example_is_json():
    assert isinstance(json.loads(EXAMPLE.read_text(encoding="utf-8")), dict)
