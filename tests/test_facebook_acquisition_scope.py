"""Offline regressions against the real config-to-Facebook URL path."""

from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest

from ai_marketplace_monitor import facebook
from ai_marketplace_monitor.config import Config
from ai_marketplace_monitor.facebook import (
    FacebookItemConfig,
    FacebookMarketplace,
    FacebookMarketplaceConfig,
)
from ai_marketplace_monitor.webui.hanggent_integration import (
    HanggentIntegrationService,
    HanggentWatch,
)


def search_urls(item: FacebookItemConfig, account: FacebookMarketplaceConfig) -> list[str]:
    market = FacebookMarketplace("facebook", None)
    market.page = object()
    market.config = account
    market.translator = lambda text: text
    urls: list[str] = []
    market.goto_url = urls.append
    with (
        patch.object(market, "login", side_effect=AssertionError("offline test attempted login")),
        patch.object(facebook.FacebookSearchResultPage, "get_listings", return_value=[]),
        patch.object(facebook.time, "sleep"),
        patch.object(facebook.counter, "increment"),
    ):
        assert list(market.search(item)) == []
    return urls


@pytest.mark.parametrize(
    "country,city,currency", [("can", "vancouver", "CAD"), ("usa", "houston", "USD")]
)
def test_hanggent_watch_searches_shared_account_city(
    tmp_path: Path, country: str, city: str, currency: str
) -> None:
    service = HanggentIntegrationService(tmp_path, start_worker=False)
    service.connect_account(8, {"search_city": city})
    service.upsert(
        "hanggent_u8_w6",
        HanggentWatch(
            ["Tesla Model 3", "Tesla Model Y"], country, min_price=10000, max_price=40000
        ),
    )
    config = Config([tmp_path / "u8" / "config.toml"])
    item = config.item["hanggent_u8_w6"]
    urls = search_urls(item, config.marketplace["facebook"])
    assert [urlsplit(url).path for url in urls] == [f"/marketplace/{city}/search"] * 2
    assert item.currency == [currency]
    for url in urls:
        query = parse_qs(urlsplit(url).query)
        assert "radius" not in query
        assert query["minPrice"] == ["10000"]
        assert query["maxPrice"] == ["40000"]


def test_account_city_update_applies_without_resaving_watch(tmp_path: Path) -> None:
    service = HanggentIntegrationService(tmp_path, start_worker=False)
    service.connect_account(8, {"search_city": "vancouver"})
    service.upsert("hanggent_u8_w6", HanggentWatch(["Tesla"], "can"))
    service.connect_account(8, {"search_city": "calgary"})
    config = Config([tmp_path / "u8" / "config.toml"])
    urls = search_urls(config.item["hanggent_u8_w6"], config.marketplace["facebook"])
    assert [urlsplit(url).path for url in urls] == ["/marketplace/calgary/search"]


@pytest.mark.parametrize("country,currency", [("can", "CAD"), ("usa", "USD")])
def test_legacy_snapshot_uses_account_geometry_without_rewriting(
    tmp_path: Path, country: str, currency: str
) -> None:
    snapshot = tmp_path / "sealed-config.toml"
    original = (
        '[marketplace.facebook]\nsearch_city = ["burnaby", "calgary"]\n'
        "radius = [10, 100]\n[user.hanggent]\nnotify_with = []\n"
        '[item.hanggent_u8_w6]\nsearch_phrases = ["Tesla"]\n'
        f'search_region = "{country}"\nmarketplace = "facebook"\n'
    )
    snapshot.write_text(original, encoding="utf-8")
    config = Config([snapshot])
    item = config.item["hanggent_u8_w6"]
    urls = search_urls(item, config.marketplace["facebook"])
    assert [urlsplit(url).path for url in urls] == [
        "/marketplace/burnaby/search",
        "/marketplace/calgary/search",
    ]
    assert [parse_qs(urlsplit(url).query)["radius"] for url in urls] == [["10"], ["100"]]
    assert item.currency == [currency, currency]
    assert snapshot.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("name", ["vehicle", "hanggent_u0_w6", "hanggent_u8_w6_extra"])
def test_generic_regional_monitor_keeps_region_expansion(tmp_path: Path, name: str) -> None:
    path = tmp_path / "generic.toml"
    path.write_text(
        '[marketplace.facebook]\nsearch_city = "vancouver"\n'
        f"[user.me]\nnotify_with = []\n[item.{name}]\n"
        'search_phrases = ["Tesla"]\nsearch_region = "can"\n',
        encoding="utf-8",
    )
    config = Config([path])
    item = config.item[name]
    urls = search_urls(item, config.marketplace["facebook"])
    assert len(urls) == 9
    assert all("/vancouver/" not in url for url in urls)
    assert item.currency == ["CAD"] * 9
    assert all(parse_qs(urlsplit(url).query)["radius"] == ["805"] for url in urls)


def test_hanggent_without_account_city_fails_without_inventing_geometry(tmp_path: Path) -> None:
    path = tmp_path / "missing-city.toml"
    path.write_text(
        "[marketplace.facebook]\n[user.me]\nnotify_with = []\n"
        '[item.hanggent_u8_w6]\nsearch_phrases = ["Tesla"]\n'
        'marketplace = "facebook"\nsearch_region = "can"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="No search_city"):
        Config([path])


def test_city_currency_conversion_does_not_leak_into_next_city() -> None:
    item = FacebookItemConfig(
        name="vehicle",
        marketplace="facebook",
        search_phrases=["Tesla"],
        search_city=["vancouver", "houston"],
        radius=[10, 100],
        currency=["CAD", "USD"],
        min_price="10000 CAD",
        max_price="40000 CAD",
    )
    with patch.object(facebook, "CurrencyConverter") as converter:
        converter.return_value.convert.side_effect = lambda amount, source, target: amount // 2
        urls = search_urls(item, FacebookMarketplaceConfig(name="facebook"))
    first, second = [parse_qs(urlsplit(url).query) for url in urls]
    assert first["minPrice"] == ["10000"] and first["maxPrice"] == ["40000"]
    assert second["minPrice"] == ["5000"] and second["maxPrice"] == ["20000"]
    assert second["radius"] == ["100"]


@pytest.mark.parametrize("category", [None, "vehicles", "free"])
def test_each_city_and_phrase_has_its_own_query_options(category: str | None) -> None:
    item = FacebookItemConfig(
        name="vehicle",
        marketplace="facebook",
        search_phrases=["Tesla Model 3", "Tesla Model Y"],
        search_city=["vancouver", "calgary"],
        radius=[10, 100],
        min_price="10000",
        max_price="40000",
        category=category,
        condition=["used_good"],
        date_listed=[7],
        sort_by="new",
        delivery_method=["local_pick_up"],
        availability=["in"],
    )
    urls = search_urls(item, FacebookMarketplaceConfig(name="facebook"))
    assert len(urls) == 4
    for index, url in enumerate(urls):
        query = parse_qs(urlsplit(url).query)
        assert query["radius"] == ["10" if index < 2 else "100"]
        assert query["query"] == ["Tesla Model 3" if index % 2 == 0 else "Tesla Model Y"]
        assert query["itemCondition"] == ["used_good"]
        assert query["daysSinceListed"] == ["7"]
        assert query["sortBy"] == ["creation_time_descend"]
        assert query["deliveryMethod"] == ["local_pick_up"]
        assert query["availability"] == ["in"]
        if category == "free":
            assert "minPrice" not in query and "maxPrice" not in query
        else:
            assert query["minPrice"] == ["10000"]
            assert query["maxPrice"] == ["40000"]
        assert query.get("category") == ([category] if category else None)
