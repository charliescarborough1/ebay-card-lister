"""Tests for TCGCSV Pokémon client and CompsService pricing logic."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from ebay_lister.config import POKEMON_CATEGORY_ID, SPORTS_CATEGORY_ID, Settings
from ebay_lister.models import CardDomain, CompConfidence, CompEntry
from ebay_lister.pricing import CompsService, TcgcsvClient


class FakeEbayBrowseClient:
    """Minimal async stub matching the eBay Browse search interface."""

    def __init__(self, listings: list[Any] | None = None, error: Exception | None = None) -> None:
        self.listings = listings or []
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def search_active_listings(
        self,
        query: str,
        category_id: str,
        limit: int = 15,
    ) -> list[Any]:
        self.calls.append({"query": query, "category_id": category_id, "limit": limit})
        if self.error is not None:
            raise self.error
        return self.listings[:limit]


def _make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "cache_dir": tmp_path / "cache",
        "tcgcsv_user_agent": "eBayCardListerTest/1.0",
        "tcgcsv_cache_ttl_hours": 24,
        "high_value_review_threshold": 75.0,
    }
    defaults.update(overrides)
    return Settings(**defaults)


@pytest.mark.asyncio
async def test_tcgcsv_client_fetches_joins_and_caches_with_custom_user_agent(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path)
    client = TcgcsvClient(settings)

    groups_payload = {
        "success": True,
        "errors": [],
        "results": [
            {
                "groupId": 23237,
                "name": "SV03: Obsidian Flames",
                "abbreviation": "OBF",
                "categoryId": 3,
            },
            {
                "groupId": 3170,
                "name": "SWSH12: Silver Tempest",
                "abbreviation": "SWSH12",
                "categoryId": 3,
            },
        ],
    }
    products_payload = {
        "success": True,
        "errors": [],
        "results": [
            {
                "productId": 502555,
                "name": "Charizard ex - 125/197",
                "cleanName": "Charizard ex 125 197",
                "url": "https://www.tcgplayer.com/product/502555/charizard-ex",
                "extendedData": [
                    {"name": "Number", "displayName": "Card Number", "value": "125/197"},
                    {"name": "Rarity", "displayName": "Rarity", "value": "Double Rare"},
                ],
            },
            {
                "productId": 502556,
                "name": "Charmander - 026/197",
                "cleanName": "Charmander 026 197",
                "url": "https://www.tcgplayer.com/product/502556/charmander",
                "extendedData": [
                    {"name": "Number", "displayName": "Card Number", "value": "026/197"},
                ],
            },
        ],
    }
    prices_payload = {
        "success": True,
        "errors": [],
        "results": [
            {
                "productId": 502555,
                "lowPrice": 5.10,
                "midPrice": 6.50,
                "highPrice": 14.00,
                "marketPrice": 6.25,
                "subTypeName": "Holofoil",
            },
            {
                "productId": 502555,
                "lowPrice": 4.00,
                "midPrice": 5.00,
                "highPrice": 9.00,
                "marketPrice": 4.50,
                "subTypeName": "Reverse Holofoil",
            },
            {
                "productId": 502556,
                "lowPrice": 0.10,
                "midPrice": 0.25,
                "highPrice": 1.00,
                "marketPrice": 0.20,
                "subTypeName": "Normal",
            },
        ],
    }

    with respx.mock(assert_all_called=True) as mock:
        groups_route = mock.get("https://tcgcsv.com/tcgplayer/3/groups").mock(
            return_value=httpx.Response(200, json=groups_payload)
        )
        products_route = mock.get("https://tcgcsv.com/tcgplayer/3/23237/products").mock(
            return_value=httpx.Response(200, json=products_payload)
        )
        prices_route = mock.get("https://tcgcsv.com/tcgplayer/3/23237/prices").mock(
            return_value=httpx.Response(200, json=prices_payload)
        )

        comps = await client.search_pokemon_comps(
            query="Charizard ex OBF",
            card_number="125/197",
            finish_hint="Holofoil",
        )

        assert groups_route.call_count == 1
        assert products_route.call_count == 1
        assert prices_route.call_count == 1

        for route in (groups_route, products_route, prices_route):
            req = route.calls[0].request
            assert req.headers["user-agent"] == "eBayCardListerTest/1.0"

        assert len(comps) == 2
        assert comps[0].source == "tcgcsv"
        assert comps[0].title == "Charizard ex - 125/197"
        assert comps[0].subtype == "Holofoil"
        assert comps[0].market_price == 6.25
        assert comps[0].low_price == 5.10
        assert comps[0].mid_price == 6.50
        assert comps[0].price == 6.25
        assert comps[0].url == "https://www.tcgplayer.com/product/502555/charizard-ex"

        # Cache files should exist on disk under cache_dir / "tcgcsv"
        tcg_cache_dir = settings.cache_dir / "tcgcsv"
        assert (tcg_cache_dir / "groups.json").exists()
        assert (tcg_cache_dir / "group_23237_products.json").exists()
        assert (tcg_cache_dir / "group_23237_prices.json").exists()

        # Second call within TTL must hit disk cache with zero additional HTTP requests
        cached_comps = await client.search_pokemon_comps(
            query="Charizard ex",
            set_hint="Obsidian Flames",
            card_number="125/197",
            finish_hint="Holofoil",
        )
        assert len(cached_comps) == 2
        assert groups_route.call_count == 1
        assert products_route.call_count == 1
        assert prices_route.call_count == 1


@pytest.mark.asyncio
async def test_tcgcsv_client_refetches_when_cache_expired(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, tcgcsv_cache_ttl_hours=1)
    client = TcgcsvClient(settings)

    groups_payload = {
        "results": [
            {"groupId": 604, "name": "Base Set", "abbreviation": "BS", "categoryId": 3},
        ]
    }
    products_payload = {
        "results": [
            {
                "productId": 42382,
                "name": "Charizard",
                "url": "https://www.tcgplayer.com/product/42382",
                "extendedData": [{"name": "Number", "value": "4/102"}],
            }
        ]
    }
    prices_v1 = {
        "results": [
            {
                "productId": 42382,
                "lowPrice": 180.0,
                "midPrice": 210.0,
                "marketPrice": 200.0,
                "subTypeName": "Holofoil",
            }
        ]
    }
    prices_v2 = {
        "results": [
            {
                "productId": 42382,
                "lowPrice": 190.0,
                "midPrice": 225.0,
                "marketPrice": 220.0,
                "subTypeName": "Holofoil",
            }
        ]
    }

    with respx.mock() as mock:
        mock.get("https://tcgcsv.com/tcgplayer/3/groups").mock(
            return_value=httpx.Response(200, json=groups_payload)
        )
        mock.get("https://tcgcsv.com/tcgplayer/3/604/products").mock(
            return_value=httpx.Response(200, json=products_payload)
        )
        prices_route = mock.get("https://tcgcsv.com/tcgplayer/3/604/prices").mock(
            side_effect=[
                httpx.Response(200, json=prices_v1),
                httpx.Response(200, json=prices_v2),
            ]
        )

        first = await client.search_pokemon_comps("Charizard", set_hint="Base Set", card_number="4")
        assert first[0].market_price == 200.0

        # Expire only the prices cache file by setting mtime 2 hours in the past
        prices_cache = settings.cache_dir / "tcgcsv" / "group_604_prices.json"
        old_ts = time.time() - 7200
        os.utime(prices_cache, (old_ts, old_ts))

        second = await client.search_pokemon_comps(
            "Charizard",
            set_hint="Base Set",
            card_number="4",
        )
        assert second[0].market_price == 220.0
        assert prices_route.call_count == 2


@pytest.mark.asyncio
async def test_comps_service_pokemon_high_confidence_when_sources_agree(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    tcg_client = TcgcsvClient(settings)

    ebay_listings = [
        CompEntry(source="ebay_browse", title="Lugia VSTAR 139/195 #1", price=11.00),
        CompEntry(source="ebay_browse", title="Lugia VSTAR 139/195 #2", price=12.00),
        CompEntry(source="ebay_browse", title="Lugia VSTAR 139/195 #3", price=13.00),
    ]
    ebay_client = FakeEbayBrowseClient(ebay_listings)
    service = CompsService(settings=settings, tcgcsv_client=tcg_client, ebay_client=ebay_client)

    with respx.mock() as mock:
        mock.get("https://tcgcsv.com/tcgplayer/3/groups").mock(
            return_value=httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "groupId": 3170,
                            "name": "SWSH12: Silver Tempest",
                            "abbreviation": "SWSH12",
                        }
                    ]
                },
            )
        )
        mock.get("https://tcgcsv.com/tcgplayer/3/3170/products").mock(
            return_value=httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "productId": 451396,
                            "name": "Lugia VSTAR",
                            "url": "https://www.tcgplayer.com/product/451396",
                            "extendedData": [{"name": "Number", "value": "139/195"}],
                        }
                    ]
                },
            )
        )
        mock.get("https://tcgcsv.com/tcgplayer/3/3170/prices").mock(
            return_value=httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "productId": 451396,
                            "lowPrice": 10.50,
                            "midPrice": 12.25,
                            "marketPrice": 12.00,
                            "subTypeName": "Holofoil",
                        }
                    ]
                },
            )
        )

        result = await service.find_comps(
            query="Lugia VSTAR Silver Tempest 139/195",
            category_id=POKEMON_CATEGORY_ID,
            set_hint="Silver Tempest",
            card_number="139/195",
            finish_hint="Holofoil",
        )

    assert result.domain == CardDomain.POKEMON
    assert result.suggested_price == 12.00
    assert result.confidence == CompConfidence.HIGH
    assert "price_divergence_review" not in result.flags
    assert "no_comps_found" not in result.flags
    assert result.price_range == (11.00, 13.00)
    assert len(result.comps) == 4
    assert ebay_client.calls[0]["limit"] == 15


@pytest.mark.asyncio
async def test_comps_service_pokemon_divergence_triggers_medium_and_flag(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    tcg_client = TcgcsvClient(settings)

    # eBay median = 25.00 vs TCGCSV market = 10.00 (>25% divergence)
    ebay_listings = [
        CompEntry(source="ebay_browse", title="Pikachu Promo #1", price=24.00),
        CompEntry(source="ebay_browse", title="Pikachu Promo #2", price=25.00),
        CompEntry(source="ebay_browse", title="Pikachu Promo #3", price=26.00),
    ]
    ebay_client = FakeEbayBrowseClient(ebay_listings)
    service = CompsService(settings=settings, tcgcsv_client=tcg_client, ebay_client=ebay_client)

    with respx.mock() as mock:
        mock.get("https://tcgcsv.com/tcgplayer/3/groups").mock(
            return_value=httpx.Response(
                200,
                json={"results": [{"groupId": 101, "name": "SV01: Scarlet & Violet"}]},
            )
        )
        mock.get("https://tcgcsv.com/tcgplayer/3/101/products").mock(
            return_value=httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "productId": 9001,
                            "name": "Pikachu",
                            "url": "https://www.tcgplayer.com/product/9001",
                        }
                    ]
                },
            )
        )
        mock.get("https://tcgcsv.com/tcgplayer/3/101/prices").mock(
            return_value=httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "productId": 9001,
                            "lowPrice": 9.00,
                            "midPrice": 10.50,
                            "marketPrice": 10.00,
                            "subTypeName": "Holofoil",
                        }
                    ]
                },
            )
        )

        result = await service.find_comps(
            query="Pikachu",
            category_id=POKEMON_CATEGORY_ID,
            set_hint="Scarlet & Violet",
        )

    assert result.domain == CardDomain.POKEMON
    assert result.suggested_price == 10.00  # Anchored to TCGCSV market_price
    assert result.confidence == CompConfidence.MEDIUM
    assert "price_divergence_review" in result.flags
    assert len(result.comps) == 4


@pytest.mark.asyncio
async def test_comps_service_sports_trimmed_median_and_low_confidence_flag(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path)
    tcg_client = TcgcsvClient(settings)

    # 5 comps with outliers (2.00 and 200.00 trimmed -> median of [14, 15, 16] = 15.00)
    ebay_listings = [
        CompEntry(source="ebay_browse", title="2023 Topps Chrome Shohei Ohtani #1", price=2.00),
        CompEntry(source="ebay_browse", title="2023 Topps Chrome Shohei Ohtani #2", price=14.00),
        CompEntry(source="ebay_browse", title="2023 Topps Chrome Shohei Ohtani #3", price=15.00),
        CompEntry(source="ebay_browse", title="2023 Topps Chrome Shohei Ohtani #4", price=16.00),
        CompEntry(source="ebay_browse", title="2023 Topps Chrome Shohei Ohtani #5", price=200.00),
    ]
    ebay_client = FakeEbayBrowseClient(ebay_listings)
    service = CompsService(settings=settings, tcgcsv_client=tcg_client, ebay_client=ebay_client)

    # Ensure TCGCSV is NOT called for sports cards
    with respx.mock(assert_all_called=False) as mock:
        groups_route = mock.get("https://tcgcsv.com/tcgplayer/3/groups").mock(
            return_value=httpx.Response(200, json={"results": []})
        )

        result = await service.find_comps(
            query="2023 Topps Chrome Shohei Ohtani",
            category_id=SPORTS_CATEGORY_ID,
        )

        assert groups_route.call_count == 0

    assert result.domain == CardDomain.SPORTS
    assert result.suggested_price == 15.00
    assert result.confidence == CompConfidence.LOW
    assert "sports_active_comps_only_review" in result.flags
    assert "high_value_review" not in result.flags
    assert result.price_range == (2.00, 200.00)
    assert len(result.comps) == 5


@pytest.mark.asyncio
async def test_comps_service_high_value_flag_triggered_above_threshold(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, high_value_review_threshold=75.0)
    tcg_client = TcgcsvClient(settings)

    ebay_listings = [
        CompEntry(source="ebay_browse", title="1999 Base Set Charizard #1", price=210.00),
        CompEntry(source="ebay_browse", title="1999 Base Set Charizard #2", price=230.00),
    ]
    ebay_client = FakeEbayBrowseClient(ebay_listings)
    service = CompsService(settings=settings, tcgcsv_client=tcg_client, ebay_client=ebay_client)

    with respx.mock() as mock:
        mock.get("https://tcgcsv.com/tcgplayer/3/groups").mock(
            return_value=httpx.Response(
                200,
                json={"results": [{"groupId": 604, "name": "Base Set", "abbreviation": "BS"}]},
            )
        )
        mock.get("https://tcgcsv.com/tcgplayer/3/604/products").mock(
            return_value=httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "productId": 42382,
                            "name": "Charizard",
                            "extendedData": [{"name": "Number", "value": "4/102"}],
                        }
                    ]
                },
            )
        )
        mock.get("https://tcgcsv.com/tcgplayer/3/604/prices").mock(
            return_value=httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "productId": 42382,
                            "lowPrice": 180.00,
                            "midPrice": 215.00,
                            "marketPrice": 220.00,
                            "subTypeName": "Holofoil",
                        }
                    ]
                },
            )
        )

        result = await service.find_comps(
            query="Charizard Base Set 4/102",
            category_id=POKEMON_CATEGORY_ID,
            set_hint="Base Set",
            card_number="4/102",
        )

    assert result.suggested_price == 220.00
    assert result.confidence == CompConfidence.HIGH
    assert "high_value_review" in result.flags


@pytest.mark.asyncio
async def test_comps_service_never_invents_price_when_no_comps_found(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    tcg_client = TcgcsvClient(settings)
    ebay_client = FakeEbayBrowseClient([])
    service = CompsService(settings=settings, tcgcsv_client=tcg_client, ebay_client=ebay_client)

    with respx.mock() as mock:
        mock.get("https://tcgcsv.com/tcgplayer/3/groups").mock(
            return_value=httpx.Response(200, json={"results": []})
        )

        pokemon_result = await service.find_comps(
            query="Nonexistent Promo Card 999/999",
            category_id=POKEMON_CATEGORY_ID,
        )

    assert pokemon_result.suggested_price is None
    assert pokemon_result.price_range is None
    assert pokemon_result.confidence == CompConfidence.LOW
    assert "no_comps_found" in pokemon_result.flags
    assert pokemon_result.comps == []

    sports_result = await service.find_comps(
        query="Obscure 1/1 Printing Plate",
        category_id=SPORTS_CATEGORY_ID,
    )
    assert sports_result.suggested_price is None
    assert sports_result.price_range is None
    assert sports_result.confidence == CompConfidence.LOW
    assert "no_comps_found" in sports_result.flags
    assert "sports_active_comps_only_review" in sports_result.flags
    assert sports_result.comps == []


@pytest.mark.asyncio
async def test_comps_service_pokemon_single_source_fallbacks(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    tcg_client = TcgcsvClient(settings)

    # 1) eBay-only with >= 3 comps -> MEDIUM confidence, trimmed median
    ebay_client = FakeEbayBrowseClient(
        [
            CompEntry(source="ebay_browse", title="Promo Card #1", price=1.00),
            CompEntry(source="ebay_browse", title="Promo Card #2", price=10.00),
            CompEntry(source="ebay_browse", title="Promo Card #3", price=11.00),
            CompEntry(source="ebay_browse", title="Promo Card #4", price=12.00),
            CompEntry(source="ebay_browse", title="Promo Card #5", price=99.00),
        ]
    )
    service = CompsService(settings=settings, tcgcsv_client=tcg_client, ebay_client=ebay_client)

    with respx.mock() as mock:
        mock.get("https://tcgcsv.com/tcgplayer/3/groups").mock(
            return_value=httpx.Response(200, json={"results": []})
        )
        res = await service.find_comps(query="Promo Card", category_id=POKEMON_CATEGORY_ID)

    assert res.suggested_price == 11.00
    assert res.confidence == CompConfidence.MEDIUM
    assert "price_divergence_review" not in res.flags

    # 2) eBay-only with < 3 comps (sparse) -> LOW confidence
    sparse_service = CompsService(
        settings=settings,
        tcgcsv_client=tcg_client,
        ebay_client=FakeEbayBrowseClient(
            [CompEntry(source="ebay_browse", title="Promo Card #1", price=10.00)]
        ),
    )
    sparse_res = await sparse_service.find_comps(
        query="Promo Card",
        category_id=POKEMON_CATEGORY_ID,
    )
    assert sparse_res.suggested_price == 10.00
    assert sparse_res.confidence == CompConfidence.LOW


@pytest.mark.asyncio
async def test_tcgcsv_client_handles_404_empty_group_products(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    client = TcgcsvClient(settings)

    with respx.mock() as mock:
        mock.get("https://tcgcsv.com/tcgplayer/3/groups").mock(
            return_value=httpx.Response(
                200,
                json={"results": [{"groupId": 9999, "name": "Empty Set", "abbreviation": "EMP"}]},
            )
        )
        mock.get("https://tcgcsv.com/tcgplayer/3/9999/products").mock(
            return_value=httpx.Response(404, json={"success": False, "results": []})
        )
        mock.get("https://tcgcsv.com/tcgplayer/3/9999/prices").mock(
            return_value=httpx.Response(404, json={"success": False, "results": []})
        )

        comps = await client.search_pokemon_comps(query="Pikachu", set_hint="Empty Set")

    assert comps == []

