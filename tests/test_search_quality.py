"""Offline source-contract regressions; none of these fixtures prove live Facebook."""

import hashlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ai_marketplace_monitor import facebook, tenant_worker
from ai_marketplace_monitor import monitor as monitor_module
from ai_marketplace_monitor.config import Config
from ai_marketplace_monitor.listing import Listing
from ai_marketplace_monitor.webui.hanggent_integration import (
    HanggentIntegrationService,
    HanggentWatch,
)
from ai_marketplace_monitor.webui.run_receipts import RunReceipts


def card(identifier: str = "123") -> Listing:
    return Listing(
        "facebook",
        "",
        identifier,
        "2021 Tesla Model 3 RWD",
        "",
        "$25,000",
        f"https://www.facebook.com/marketplace/item/{identifier}/",
        "Vancouver",
        "",
        "",
        "",
    )


def strict_market(monkeypatch: pytest.MonkeyPatch, text: str) -> facebook.FacebookMarketplace:
    market = facebook.FacebookMarketplace("facebook", None)

    def visit(url: str, **kwargs: Any) -> SimpleNamespace:
        market.page.url = url
        return SimpleNamespace(status=200)

    market.page = SimpleNamespace(
        url="",
        goto=visit,
        evaluate=lambda _: None,
        wait_for_timeout=lambda _: None,
        context=SimpleNamespace(storage_state=lambda: {}),
        locator=lambda selector: SimpleNamespace(inner_text=lambda **kwargs: text),
    )
    market.config = facebook.FacebookMarketplaceConfig(name="facebook")
    market.translator = lambda x: x
    market.require_verified_session = True
    monkeypatch.setattr(facebook, "verify_facebook_session", lambda page: None)
    monkeypatch.setattr(facebook.time, "sleep", lambda _: None)
    return market


def monitor_rows(
    monkeypatch: pytest.MonkeyPatch,
    market: facebook.FacebookMarketplace,
    phrases: list[str],
) -> list[dict]:
    item = facebook.FacebookItemConfig(
        name="hanggent_u8_w6",
        marketplace="facebook",
        search_city="vancouver",
        currency="CAD",
        search_phrases=phrases,
    )
    monkeypatch.setattr(market, "configure", lambda *args, **kwargs: None)
    monkeypatch.setitem(monitor_module.supported_marketplaces, "facebook", lambda *args: market)
    monkeypatch.setattr(
        monitor_module, "KeyboardMonitor", lambda: SimpleNamespace(start=lambda: None)
    )
    monitor = monitor_module.MarketplaceMonitor.__new__(monitor_module.MarketplaceMonitor)
    monitor.config = SimpleNamespace(
        item={item.name: item}, marketplace={"facebook": market.config}
    )
    monitor.active_marketplaces = {}
    monitor.logger = None
    monitor.load_config_file = lambda: None
    monitor._launch_browser = lambda: None
    monitor._select_translator = lambda language: None
    return monitor.run_item_once(item.name, collect_only=True)


@pytest.mark.parametrize("duplicate_viewport", [False, True])
def test_actual_search_budget_counts_new_urls_across_queries(
    monkeypatch: pytest.MonkeyPatch, duplicate_viewport: bool
) -> None:
    market = strict_market(monkeypatch, "")
    first = [card(str(i)) for i in range(300)]
    repeated = [card(str(i)) for i in range(200)]
    for row in repeated:
        row.post_url += "?ref=second-query"
    new = [card(str(i)) for i in range(300, 500)]
    batches = iter(
        [first, repeated, repeated + new] if duplicate_viewport else [first, repeated + new]
    )
    markers = iter(
        ["end_of_results", None, "end_of_results"]
        if duplicate_viewport
        else ["end_of_results"] * 2
    )
    monkeypatch.setattr(facebook.FacebookSearchResultPage, "get_listings", lambda _: next(batches))
    monkeypatch.setattr(
        facebook.FacebookSearchResultPage, "source_end_marker", lambda _: next(markers)
    )
    rows = monitor_rows(monkeypatch, market, ["Tesla", "Model 3"])
    assert len(rows) == 500
    assert len({row["url"].split("?")[0] for row in rows}) == 500
    assert market.search_coverage["unique_count"] == 500
    assert market.search_coverage["queries"][1]["unique_count"] == 400
    assert market.search_coverage["queries"][1]["parsed_count"] == 400
    assert market.search_coverage["queries"][1]["discovered_count"] == (
        600 if duplicate_viewport else 400
    )
    assert market.search_coverage["status"] == "partial"


@pytest.mark.parametrize("growing", [False, True])
def test_global_duplicates_retain_no_growth_and_scroll_bounds(
    monkeypatch: pytest.MonkeyPatch, growing: bool
) -> None:
    strict_market(monkeypatch, "")
    result = facebook.FacebookSearchResultPage(
        SimpleNamespace(evaluate=lambda _: None, wait_for_timeout=lambda _: None),
        lambda x: x,
        None,
    )
    calls = []

    def batch() -> list[Listing]:
        calls.append(True)
        return [card(str(i)) for i in range(len(calls) if growing else 1)]

    monkeypatch.setattr(result, "get_listings", batch)
    monkeypatch.setattr(result, "source_end_marker", lambda: None)
    rows, coverage = result.collect_bounded(
        seen_urls={card(str(i)).post_url for i in range(10)}, max_results=1
    )
    assert rows == []
    assert len(calls) == (8 if growing else 2)
    assert coverage["stop_reason"] == ("scroll_budget" if growing else "no_growth")
    assert not coverage["coverage_complete"]
    assert coverage["observed_scope_status"] == "unknown"


@pytest.mark.parametrize(
    "card_quote,detail_quote,kind,raw_quote,price,source",
    [
        ("CA$500/month", "CA$500\n/month", "financing", "CA$500\n/month", None, "listing_detail"),
        ("CA$125/week", "CA$125\n/week", "financing", "CA$125\n/week", None, "listing_detail"),
        (
            "CA$500/month",
            "CA$500\nmonthly",
            "financing",
            "CA$500\nmonthly",
            None,
            "listing_detail",
        ),
        (
            "CA$1000 downpayment",
            "CA$1000\ndown payment",
            "deposit",
            "CA$1000\ndown payment",
            None,
            "listing_detail",
        ),
        ("CA$500/month", "CA$500", "financing", "CA$500/month", None, "listing_card"),
        ("CA$1000 deposit", "CA$1000", "deposit", "CA$1000 deposit", None, "listing_card"),
        ("Contact seller", "CA$25000", "whole_price", "CA$25000", 25000, "listing_detail"),
        ("CA$1", "CA$500", "placeholder", "CA$1", None, "listing_card"),
        (
            "CA$500/month",
            "CA$25000 full price",
            "whole_price",
            "CA$25000 full price",
            25000,
            "listing_detail",
        ),
        ("CA$25000", "CA$24000", "whole_price", "CA$24000", 24000, "listing_detail"),
    ],
)
def test_actual_search_monitor_preserves_price_qualifiers(
    monkeypatch: pytest.MonkeyPatch,
    card_quote: str,
    detail_quote: str,
    kind: str,
    raw_quote: str,
    price: int | None,
    source: str,
) -> None:
    text = (
        "Year: 2021\nMake: Tesla\nModel: Model 3\nDrivetrain: AWD\nMileage: 40000 km\n"
        f"Price: {detail_quote}\nDescription: financing and deposits available from other dealers"
    )
    market = strict_market(monkeypatch, text)
    row = card()
    row.raw_price = card_quote
    monkeypatch.setattr(facebook.FacebookSearchResultPage, "get_listings", lambda _: [row])
    monkeypatch.setattr(
        facebook.FacebookSearchResultPage, "source_end_marker", lambda _: "end_of_results"
    )
    (emitted,) = monitor_rows(monkeypatch, market, ["Tesla"])
    assert emitted["price"] == price
    assert emitted["price_type"] == kind
    assert emitted["raw_price"] == raw_quote
    assert emitted["field_evidence"]["price_type"]["source"] == source
    assert emitted["detail_status"] == ("verified" if price is not None else "partial")
    assert emitted["currency"] == "CAD"
    assert emitted["field_evidence"]["currency"]["source"] == source


@pytest.mark.parametrize(
    "label", ["Price:\n", "Price\n", "Full price: ", "Cash price: ", "Total price: "]
)
def test_actual_monitor_retains_explicit_whole_price_labels(
    monkeypatch: pytest.MonkeyPatch, label: str
) -> None:
    market = strict_market(
        monkeypatch,
        "Year: 2021\nMake: Tesla\nModel: Model 3\nDrivetrain: AWD\nMileage: 40000 km\n"
        f"{label}CA$25000\nDescription: monthly financing available elsewhere",
    )
    row = card()
    row.raw_price = "CA$500/month" if "price" in label else "Contact seller"
    monkeypatch.setattr(facebook.FacebookSearchResultPage, "get_listings", lambda _: [row])
    monkeypatch.setattr(
        facebook.FacebookSearchResultPage, "source_end_marker", lambda _: "end_of_results"
    )
    (emitted,) = monitor_rows(monkeypatch, market, ["Tesla"])
    assert emitted["price"] == 25000
    assert emitted["raw_price"] == "CA$25000"
    assert emitted["price_type"] == "whole_price"
    assert emitted["detail_status"] == "verified"
    assert emitted["field_evidence"]["currency"]["source"] == "listing_detail"


def test_watch_geometry_is_independent_and_legacy_account_fallback_survives(
    tmp_path: Path,
) -> None:
    service = HanggentIntegrationService(tmp_path, start_worker=False)
    service.connect_account(8, {"search_city": "vancouver"})
    service.upsert(
        "hanggent_u8_w6",
        HanggentWatch(["Tesla"], "can", search_city="calgary", search_radius_km=25),
    )
    service.upsert(
        "hanggent_u8_w7",
        HanggentWatch(["Ford"], "can", search_city="toronto", search_radius_km=50),
    )
    service.upsert("hanggent_u8_w8", HanggentWatch(["Honda"], "can"))
    service.connect_account(8, {"search_city": "burnaby"})
    config = Config([tmp_path / "u8/config.toml"])
    assert config.item["hanggent_u8_w6"].search_city == ["calgary"]
    assert config.item["hanggent_u8_w6"].radius == [25]
    assert config.item["hanggent_u8_w7"].search_city == ["toronto"]
    assert config.item["hanggent_u8_w8"].search_city == ["burnaby"]


@pytest.mark.parametrize(
    "city,radius",
    [
        ("Toronto", 10),
        ("x/y", 10),
        ("x" * 81, 10),
        ("calgary", None),
        (None, 25),
        ("calgary", True),
        ("calgary", 501),
        ("calgary", 0),
    ],
)
def test_watch_geometry_rejects_invalid_pair(
    tmp_path: Path, city: str | None, radius: int | None
) -> None:
    service = HanggentIntegrationService(tmp_path, start_worker=False)
    with pytest.raises(ValueError):
        service.upsert(
            "hanggent_u8_w6",
            HanggentWatch(["Tesla"], "can", search_city=city, search_radius_km=radius),
        )


def test_detail_attributes_require_labels_and_preserve_units() -> None:
    row = card()
    facebook.apply_vehicle_evidence(
        row,
        "Year: 2021\nMake: Tesla\nModel: Model 3\nDrivetrain: AWD\nMileage: 40,000 mi\nPrice: CA$25,000",
        "can",
    )
    assert row.field_evidence["drivetrain"]["value"] == "AWD"
    assert row.field_evidence["drivetrain"]["source"] == "listing_detail"
    assert row.field_evidence["mileage_km"]["value"] == 64373.76
    assert row.field_evidence["currency"]["value"] == "CAD"
    assert row.price_type == "whole_price"
    assert row.detail_status == "verified"


@pytest.mark.parametrize(
    "price,kind",
    [
        ("$500 / month", "financing"),
        ("$500/monthly", "financing"),
        ("$250 bi-weekly", "financing"),
        ("$100 weekly", "financing"),
        ("$500 per mo", "financing"),
        ("$1000 downpayment", "deposit"),
        ("$1000 down payment", "deposit"),
        ("$1", "placeholder"),
        ("$25,000", "whole_price"),
    ],
)
def test_price_semantics_and_title_are_not_detail_verification(price: str, kind: str) -> None:
    row = card()
    row.price = price
    facebook.apply_vehicle_evidence(row, "", "can")
    assert row.price_type == kind
    assert row.detail_status == "unavailable"
    assert "drivetrain" not in row.field_evidence
    assert row.field_evidence["year"]["source"] == "listing_title"
    assert row.field_evidence["currency"]["source"] == "search_region"
    assert row.field_evidence["price_type"]["source"] == "listing_card"


def test_scroll_accumulates_unique_cards_and_no_growth_is_partial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(facebook, "verify_facebook_session", lambda page: None)
    page = SimpleNamespace(evaluate=lambda _: None, wait_for_timeout=lambda _: None)
    result = facebook.FacebookSearchResultPage(page, lambda x: x, None)
    result.strict_receipt = True
    batches = iter([[card("1")], [card("1"), card("2")], [card("2")]])
    monkeypatch.setattr(result, "get_listings", lambda: next(batches))
    monkeypatch.setattr(result, "source_end_marker", lambda: None)
    rows, coverage = result.collect_bounded()
    assert [row.id for row in rows] == ["1", "2"]
    assert coverage["stop_reason"] == "no_growth"
    assert coverage["coverage_complete"] is False


def test_source_end_without_observed_scope_is_still_partial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = facebook.FacebookSearchResultPage(object(), lambda x: x, None)
    monkeypatch.setattr(result, "get_listings", lambda: [])
    monkeypatch.setattr(result, "source_end_marker", lambda: "verified_zero")
    rows, coverage = result.collect_bounded()
    assert rows == []
    assert coverage["stop_reason"] == "verified_zero"
    assert coverage["observed_scope_status"] == "unknown"
    assert not coverage["coverage_complete"]


def test_durable_coverage_is_bound_to_identity_and_survives_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "u8").mkdir()
    runs = RunReceipts(tmp_path, start_worker=False)
    runs.enqueue(
        "hanggent_u8_w6", 31, '[marketplace.facebook]\nusername="qa"\npassword="private"\n'
    )
    coverage = {
        "schema_version": 1,
        "status": "partial",
        "stop_reason": "no_growth",
        "queries": [],
    }

    def process(args: list[str], **kwargs: Any) -> SimpleNamespace:
        Path(args[-1]).write_text(
            json.dumps({"session_valid": True, "results": [], "search_coverage": coverage})
        )
        return SimpleNamespace(wait=lambda **kw: 0)

    monkeypatch.setattr(subprocess, "Popen", process)
    runs.execute(*runs.claim())
    receipt = RunReceipts(tmp_path, start_worker=False).read("hanggent_u8_w6", 31, True)
    assert receipt["search_coverage"] == coverage
    expected = hashlib.sha256(
        json.dumps(
            {"user_id": 8, "watch_id": 6, "run_id": 31, "search_coverage": coverage},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode()
    ).hexdigest()
    assert receipt["search_coverage_digest"] == expected


@pytest.mark.parametrize("status", [403, 429])
def test_access_denial_stops_without_retry(status: int) -> None:
    visits = []
    market = facebook.FacebookMarketplace("facebook", None)
    market.page = SimpleNamespace(
        goto=lambda url, **kwargs: visits.append(url) or SimpleNamespace(status=status)
    )
    with pytest.raises(PermissionError):
        market.goto_verified_url(card().post_url)
    assert visits == [card().post_url]


def test_strict_detail_reads_fresh_dom_and_retains_budget_cards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    visits = []
    text = "Year: 2022\nMake: Ford\nModel: Mustang\nDrivetrain: RWD\nMileage: 10000 km\nPrice: US$30000"
    market = facebook.FacebookMarketplace("facebook", None)

    def visit(url: str, **kwargs: Any) -> SimpleNamespace:
        visits.append(url)
        market.page.url = url
        return SimpleNamespace(status=200)

    market.page = SimpleNamespace(
        goto=visit,
        context=SimpleNamespace(storage_state=lambda: {}),
        locator=lambda selector: SimpleNamespace(inner_text=lambda **kwargs: text),
    )
    market.config = facebook.FacebookMarketplaceConfig(name="facebook")
    market.translator = lambda x: x
    market.require_verified_session = True
    rows = [card(str(i)) for i in range(32)]
    coverage = {
        "discovered_count": 32,
        "parsed_count": 32,
        "parse_failed_count": 0,
        "scroll_rounds": 1,
        "stop_reason": "no_growth",
        "coverage_complete": False,
    }
    monkeypatch.setattr(
        facebook.FacebookSearchResultPage, "collect_bounded", lambda *args, **kw: (rows, coverage)
    )
    monkeypatch.setattr(facebook, "verify_facebook_session", lambda page: None)
    monkeypatch.setattr(facebook.time, "sleep", lambda _: None)
    monkeypatch.setattr(
        Listing, "from_cache", lambda *args: pytest.fail("must not reuse cached detail")
    )
    item = facebook.FacebookItemConfig(
        name="hanggent_u8_w6",
        marketplace="facebook",
        search_city="houston",
        currency="USD",
        search_phrases=["Ford"],
    )
    actual = list(market.search(item))
    assert len(actual) == 32
    assert len(visits) == 31  # one search and 30 fresh details
    assert actual[0].field_evidence["make"]["value"] == "Ford"
    assert actual[0].detail_status == "verified"
    assert actual[-1].detail_status == "unavailable"
    assert market.search_coverage["queries"][0]["stop_reason"] == "detail_budget"
    assert market.search_coverage["detail_failed_count"] == 2


def test_result_budget_is_partial_and_keeps_500_cards(monkeypatch: pytest.MonkeyPatch) -> None:
    result = facebook.FacebookSearchResultPage(object(), lambda x: x, None)
    monkeypatch.setattr(result, "get_listings", lambda: [card(str(i)) for i in range(501)])
    monkeypatch.setattr(result, "source_end_marker", lambda: "end_of_results")
    rows, coverage = result.collect_bounded()
    assert len(rows) == 500
    assert coverage["stop_reason"] == "result_budget"
    assert not coverage["coverage_complete"]


@pytest.mark.parametrize(
    "quote,expected_price",
    [("CA$25000", 25000), ("CA$500/monthly", None), ("CA$1000 downpayment", None), ("CA$1", None)],
)
def test_actual_monitor_rows_carry_canonical_facts_matching_evidence(
    monkeypatch: pytest.MonkeyPatch,
    quote: str,
    expected_price: int | None,
) -> None:
    row = card()
    facebook.apply_vehicle_evidence(
        row,
        f"Year: 2021\nMake: Tesla\nModel: Model 3\nDrivetrain: AWD\nMileage: 40000 km\nPrice: {quote}",
        "can",
    )
    account = facebook.FacebookMarketplaceConfig(name="facebook")
    item = facebook.FacebookItemConfig(
        name="hanggent_u8_w6",
        marketplace="facebook",
        search_city="vancouver",
        currency="CAD",
        search_phrases=["Tesla"],
    )
    market = SimpleNamespace(
        configure=lambda *args, **kwargs: None,
        search=lambda item: iter([row]),
        session_verified=True,
        verified_session_candidate={},
        search_coverage={"schema_version": 1, "status": "partial", "queries": []},
    )
    monkeypatch.setitem(monitor_module.supported_marketplaces, "facebook", lambda *args: market)
    monkeypatch.setattr(
        monitor_module, "KeyboardMonitor", lambda: SimpleNamespace(start=lambda: None)
    )
    monitor = monitor_module.MarketplaceMonitor.__new__(monitor_module.MarketplaceMonitor)
    monitor.config = SimpleNamespace(item={item.name: item}, marketplace={"facebook": account})
    monitor.active_marketplaces = {}
    monitor.logger = None
    monitor.load_config_file = lambda: None
    monitor._launch_browser = lambda: None
    monitor._select_translator = lambda language: None
    emitted = monitor.run_item_once(item.name, collect_only=True)
    assert emitted[0]["price"] == expected_price
    assert emitted[0]["raw_price"] == quote
    for field, claim in emitted[0]["field_evidence"].items():
        assert emitted[0][field] == claim["value"]
    assert emitted[0]["drivetrain"] == "AWD"
    assert monitor.search_coverage == market.search_coverage


def test_parse_failure_preserves_previous_cards(monkeypatch: pytest.MonkeyPatch) -> None:
    result = facebook.FacebookSearchResultPage(
        SimpleNamespace(evaluate=lambda _: None, wait_for_timeout=lambda _: None),
        lambda x: x,
        None,
    )
    calls = []

    def batch() -> list[Listing]:
        if calls:
            raise ValueError("unsupported layout")
        calls.append(True)
        return [card()]

    monkeypatch.setattr(result, "get_listings", batch)
    monkeypatch.setattr(result, "source_end_marker", lambda: None)
    monkeypatch.setattr(facebook, "verify_facebook_session", lambda page: None)
    rows, coverage = result.collect_bounded()
    assert len(rows) == 1
    assert coverage["parse_failed_count"] == 1
    assert coverage["stop_reason"] == "parse_failure"


def test_unknown_currency_and_detail_failure_are_not_verified() -> None:
    row = card()
    facebook.apply_vehicle_evidence(
        row,
        "Year: 2021\nMake: Tesla\nModel: Model 3\nDrivetrain: AWD\nMileage: 40000 km\nPrice: 25000",
        None,
    )
    assert row.currency is None
    assert row.detail_status == "partial"
    assert "currency" not in row.field_evidence


@pytest.mark.parametrize(
    "final_url",
    [
        "https://www.facebook.com/marketplace/item/999/",
        "https://www.facebook.com/marketplace/vancouver/search",
    ],
)
def test_detail_redirect_cannot_attach_other_vehicle_facts(
    monkeypatch: pytest.MonkeyPatch, final_url: str
) -> None:
    market = facebook.FacebookMarketplace("facebook", None)
    market.page = SimpleNamespace(
        url=final_url, goto=lambda *args, **kwargs: SimpleNamespace(status=200)
    )
    monkeypatch.setattr(facebook, "verify_facebook_session", lambda page: None)
    with pytest.raises(ValueError, match="redirected"):
        market.goto_verified_url(card().post_url)


def test_rate_limited_scroll_request_stops_without_navigation() -> None:
    market = facebook.FacebookMarketplace("facebook", None)
    market.page = SimpleNamespace(
        goto=lambda *args, **kwargs: pytest.fail("must stop before retry")
    )
    market.check_source_response(
        SimpleNamespace(status=429, url="https://www.facebook.com/api/graphql/")
    )
    result = facebook.FacebookSearchResultPage(object(), lambda x: x, None)
    result.source_access_check = market.assert_source_access
    with pytest.raises(PermissionError):
        result.collect_bounded()
    with pytest.raises(PermissionError):
        market.goto_verified_url(card().post_url)


def test_tenant_worker_threads_coverage_to_public_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    coverage = {"schema_version": 1, "status": "partial", "queries": [], "unique_count": 0}
    monitor = SimpleNamespace(
        run_item_once=lambda *args, **kwargs: [],
        stop_monitor=lambda: None,
        search_coverage=coverage,
    )
    monkeypatch.setattr(tenant_worker, "MarketplaceMonitor", lambda *args: monitor)
    output = tmp_path / "output.json"
    monkeypatch.setattr(
        tenant_worker.sys, "argv", ["worker", "hanggent_u8_w6", "config.toml", str(output)]
    )
    monkeypatch.delenv("AIMM_VERIFIED_SESSION_CANDIDATE", raising=False)
    assert tenant_worker.main() == 0
    assert json.loads(output.read_text())["search_coverage"] == coverage
