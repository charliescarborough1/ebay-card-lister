"""Tests for eBay OAuth token management and async REST client."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path

import httpx
import pytest
import respx

from ebay_lister.config import Settings
from ebay_lister.ebay import EbayAPIError, EbayClient, EbayTokenManager


def _make_settings(tmp_path: Path, ebay_env: str = "sandbox") -> Settings:
    return Settings(
        ebay_env=ebay_env,  # type: ignore[arg-type]
        ebay_client_id="client-id-123",
        ebay_client_secret="client-secret-456",
        ebay_refresh_token="refresh-tok-789",
        ebay_marketplace_id="EBAY_US",
        ebay_merchant_location_key="default",
        cache_dir=tmp_path / "cache",
        auth_enabled=False,
    )


class TestEbayTokenManager:
    @respx.mock
    async def test_user_token_caching_and_force_refresh(self, tmp_path: Path) -> None:
        settings = _make_settings(tmp_path, "sandbox")
        route = respx.post("https://api.sandbox.ebay.com/identity/v1/oauth2/token").mock(
            side_effect=[
                httpx.Response(200, json={"access_token": "user-tok-1", "expires_in": 7200}),
                httpx.Response(200, json={"access_token": "user-tok-2", "expires_in": 7200}),
            ]
        )

        async with httpx.AsyncClient() as http_client:
            manager = EbayTokenManager(settings, http_client=http_client)
            t1 = await manager.get_user_access_token()
            t2 = await manager.get_user_access_token()
            t3 = await manager.get_user_access_token(force_refresh=True)

        assert t1 == "user-tok-1"
        assert t2 == "user-tok-1"
        assert t3 == "user-tok-2"
        assert route.call_count == 2

        first_req = route.calls[0].request
        expected_basic = base64.b64encode(b"client-id-123:client-secret-456").decode("ascii")
        assert first_req.headers["Authorization"] == f"Basic {expected_basic}"
        body = first_req.content.decode("utf-8")
        assert "grant_type=refresh_token" in body
        assert "refresh_token=refresh-tok-789" in body

    @respx.mock
    async def test_user_token_expiry_margin_triggers_refresh(self, tmp_path: Path) -> None:
        settings = _make_settings(tmp_path, "sandbox")
        route = respx.post("https://api.sandbox.ebay.com/identity/v1/oauth2/token").mock(
            side_effect=[
                # expires_in=30 is within the 60s margin -> immediately stale
                httpx.Response(200, json={"access_token": "short-lived", "expires_in": 30}),
                httpx.Response(200, json={"access_token": "fresh-tok", "expires_in": 7200}),
            ]
        )

        async with httpx.AsyncClient() as http_client:
            manager = EbayTokenManager(settings, http_client=http_client)
            t1 = await manager.get_user_access_token()
            t2 = await manager.get_user_access_token()

        assert t1 == "short-lived"
        assert t2 == "fresh-tok"
        assert route.call_count == 2

    @respx.mock
    async def test_concurrent_user_refresh_uses_lock(self, tmp_path: Path) -> None:
        settings = _make_settings(tmp_path, "sandbox")

        async def slow_token(_request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(0.02)
            return httpx.Response(200, json={"access_token": "locked-tok", "expires_in": 7200})

        route = respx.post("https://api.sandbox.ebay.com/identity/v1/oauth2/token").mock(
            side_effect=slow_token
        )

        async with httpx.AsyncClient() as http_client:
            manager = EbayTokenManager(settings, http_client=http_client)
            tokens = await asyncio.gather(
                manager.get_user_access_token(),
                manager.get_user_access_token(),
                manager.get_user_access_token(),
            )

        assert tokens == ["locked-tok", "locked-tok", "locked-tok"]
        assert route.call_count == 1

    @respx.mock
    async def test_app_token_production_url_and_scope(self, tmp_path: Path) -> None:
        settings = _make_settings(tmp_path, "production")
        route = respx.post("https://api.ebay.com/identity/v1/oauth2/token").mock(
            return_value=httpx.Response(
                200, json={"access_token": "app-prod-tok", "expires_in": 7200}
            )
        )

        async with httpx.AsyncClient() as http_client:
            manager = EbayTokenManager(settings, http_client=http_client)
            tok1 = await manager.get_app_access_token()
            tok2 = await manager.get_app_access_token()

        assert tok1 == "app-prod-tok"
        assert tok2 == "app-prod-tok"
        assert route.call_count == 1
        body = route.calls[0].request.content.decode("utf-8")
        assert "grant_type=client_credentials" in body
        assert "https%3A%2F%2Fapi.ebay.com%2Foauth%2Fapi_scope" in body

    async def test_missing_credentials_raises(self, tmp_path: Path) -> None:
        settings = Settings(cache_dir=tmp_path / "cache", auth_enabled=False)
        manager = EbayTokenManager(settings)
        try:
            with pytest.raises(ValueError, match="client_id"):
                await manager.get_app_access_token()
        finally:
            await manager.aclose()


class TestEbayClient:
    @respx.mock
    async def test_account_and_location_endpoints(self, tmp_path: Path) -> None:
        settings = _make_settings(tmp_path, "sandbox")
        respx.post("https://api.sandbox.ebay.com/identity/v1/oauth2/token").mock(
            return_value=httpx.Response(200, json={"access_token": "u-tok", "expires_in": 7200})
        )
        respx.get(
            "https://api.sandbox.ebay.com/sell/account/v1/program/get_opted_in_programs"
        ).mock(
            return_value=httpx.Response(
                200, json={"programs": [{"programType": "SELLING_POLICY_MANAGEMENT"}]}
            )
        )
        respx.get(
            "https://api.sandbox.ebay.com/sell/account/v1/fulfillment_policy",
            params={"marketplace_id": "EBAY_US"},
        ).mock(
            return_value=httpx.Response(
                200, json={"fulfillmentPolicies": [{"fulfillmentPolicyId": "fp1"}]}
            )
        )
        respx.get(
            "https://api.sandbox.ebay.com/sell/account/v1/payment_policy",
            params={"marketplace_id": "EBAY_US"},
        ).mock(
            return_value=httpx.Response(
                200, json={"paymentPolicies": [{"paymentPolicyId": "pp1"}]}
            )
        )
        respx.get(
            "https://api.sandbox.ebay.com/sell/account/v1/return_policy",
            params={"marketplace_id": "EBAY_US"},
        ).mock(
            return_value=httpx.Response(
                200, json={"returnPolicies": [{"returnPolicyId": "rp1"}]}
            )
        )
        respx.get("https://api.sandbox.ebay.com/sell/inventory/v1/location/default").mock(
            return_value=httpx.Response(200, json={"merchantLocationKey": "default"})
        )
        respx.get("https://api.sandbox.ebay.com/sell/inventory/v1/location/missing").mock(
            return_value=httpx.Response(404, json={"errors": [{"message": "Not found"}]})
        )

        async with httpx.AsyncClient() as http_client:
            client = EbayClient(settings, http_client=http_client)
            assert await client.get_opted_in_programs() == ["SELLING_POLICY_MANAGEMENT"]
            assert await client.get_fulfillment_policies("EBAY_US") == [
                {"fulfillmentPolicyId": "fp1"}
            ]
            assert await client.get_payment_policies("EBAY_US") == [{"paymentPolicyId": "pp1"}]
            assert await client.get_return_policies("EBAY_US") == [{"returnPolicyId": "rp1"}]
            assert await client.get_inventory_location("default") == {
                "merchantLocationKey": "default"
            }
            assert await client.get_inventory_location("missing") is None

    @respx.mock
    async def test_media_upload_uses_media_base_url_and_location_fallback(
        self, tmp_path: Path
    ) -> None:
        settings = _make_settings(tmp_path, "production")
        respx.post("https://api.ebay.com/identity/v1/oauth2/token").mock(
            return_value=httpx.Response(200, json={"access_token": "u-tok", "expires_in": 7200})
        )
        media_route = respx.post(
            "https://apim.ebay.com/commerce/media/v1_beta/image/create_image_from_file"
        ).mock(
            side_effect=[
                httpx.Response(201, json={"imageUrl": "https://i.ebayimg.com/images/g/abc.jpg"}),
                httpx.Response(
                    201,
                    headers={"Location": "https://i.ebayimg.com/images/g/from-header.jpg"},
                ),
            ]
        )

        async with httpx.AsyncClient() as http_client:
            client = EbayClient(settings, http_client=http_client)
            url1 = await client.create_image_from_file(b"fake-jpeg", "front.jpg")
            url2 = await client.create_image_from_file(b"fake-png", "back.png")

        assert url1 == "https://i.ebayimg.com/images/g/abc.jpg"
        assert url2 == "https://i.ebayimg.com/images/g/from-header.jpg"
        assert media_route.call_count == 2

    @respx.mock
    async def test_inventory_offer_and_publish_lifecycle(self, tmp_path: Path) -> None:
        settings = _make_settings(tmp_path, "sandbox")
        respx.post("https://api.sandbox.ebay.com/identity/v1/oauth2/token").mock(
            return_value=httpx.Response(200, json={"access_token": "u-tok", "expires_in": 7200})
        )
        inv_route = respx.put(
            "https://api.sandbox.ebay.com/sell/inventory/v1/inventory_item/PKM-SV1-001-001"
        ).mock(return_value=httpx.Response(204))
        create_offer_route = respx.post(
            "https://api.sandbox.ebay.com/sell/inventory/v1/offer"
        ).mock(return_value=httpx.Response(201, json={"offerId": "offer-123"}))
        update_offer_route = respx.put(
            "https://api.sandbox.ebay.com/sell/inventory/v1/offer/offer-123"
        ).mock(return_value=httpx.Response(204))
        respx.get("https://api.sandbox.ebay.com/sell/inventory/v1/offer/offer-123").mock(
            return_value=httpx.Response(
                200, json={"offerId": "offer-123", "sku": "PKM-SV1-001-001"}
            )
        )
        respx.get(
            "https://api.sandbox.ebay.com/sell/inventory/v1/offer",
            params={"sku": "PKM-MISSING"},
        ).mock(return_value=httpx.Response(404, json={"errors": [{"message": "No offers"}]}))
        respx.get(
            "https://api.sandbox.ebay.com/sell/inventory/v1/offer",
            params={"sku": "PKM-SV1-001-001"},
        ).mock(return_value=httpx.Response(200, json={"offers": [{"offerId": "offer-123"}]}))
        respx.post(
            "https://api.sandbox.ebay.com/sell/inventory/v1/offer/offer-123/publish"
        ).mock(return_value=httpx.Response(200, json={"listingId": "listing-999"}))

        async with httpx.AsyncClient() as http_client:
            client = EbayClient(settings, http_client=http_client)
            await client.create_or_replace_inventory_item("PKM-SV1-001-001", {"product": {}})
            offer_id = await client.create_offer({"sku": "PKM-SV1-001-001"})
            await client.update_offer(offer_id, {"sku": "PKM-SV1-001-001", "availableQuantity": 1})
            fetched = await client.get_offer(offer_id)
            empty_offers = await client.get_offers_by_sku("PKM-MISSING")
            offers = await client.get_offers_by_sku("PKM-SV1-001-001")
            listing_id = await client.publish_offer(offer_id)

        assert inv_route.calls[0].request.headers["Content-Language"] == "en-US"
        assert create_offer_route.calls[0].request.headers["Content-Language"] == "en-US"
        assert update_offer_route.calls[0].request.headers["Content-Language"] == "en-US"
        assert offer_id == "offer-123"
        assert fetched["offerId"] == "offer-123"
        assert empty_offers == []
        assert offers == [{"offerId": "offer-123"}]
        assert listing_id == "listing-999"

    @respx.mock
    async def test_taxonomy_metadata_and_browse_endpoints(self, tmp_path: Path) -> None:
        settings = _make_settings(tmp_path, "sandbox")
        respx.post("https://api.sandbox.ebay.com/identity/v1/oauth2/token").mock(
            return_value=httpx.Response(200, json={"access_token": "app-tok", "expires_in": 7200})
        )
        tree_route = respx.get(
            "https://api.sandbox.ebay.com/commerce/taxonomy/v1/get_default_category_tree_id",
            params={"marketplace_id": "EBAY_US"},
        ).mock(return_value=httpx.Response(200, json={"categoryTreeId": "0"}))
        respx.get(
            "https://api.sandbox.ebay.com/commerce/taxonomy/v1/category_tree/0/get_category_suggestions",
            params={"q": "charizard"},
        ).mock(
            return_value=httpx.Response(
                200,
                json={"categorySuggestions": [{"category": {"categoryId": "183454"}}]},
            )
        )
        respx.get(
            "https://api.sandbox.ebay.com/commerce/taxonomy/v1/category_tree/0/get_item_aspects_for_category",
            params={"category_id": "183454"},
        ).mock(
            return_value=httpx.Response(200, json={"aspects": [{"localizedAspectName": "Game"}]})
        )
        respx.get(
            "https://api.sandbox.ebay.com/sell/metadata/v1/marketplace/EBAY_US/get_item_condition_policies",
            params={"filter": "categoryIds:183454"},
        ).mock(return_value=httpx.Response(200, json={"itemConditionPolicies": []}))
        browse_route = respx.get(
            "https://api.sandbox.ebay.com/buy/browse/v1/item_summary/search",
            params={"q": "charizard 151", "category_ids": "183454", "limit": "10"},
        ).mock(
            return_value=httpx.Response(200, json={"itemSummaries": [{"title": "Charizard ex"}]})
        )

        async with httpx.AsyncClient() as http_client:
            client = EbayClient(settings, http_client=http_client)
            tree_id = await client.get_default_category_tree_id("EBAY_US")
            suggestions = await client.get_category_suggestions("charizard", "EBAY_US")
            aspects = await client.get_item_aspects_for_category("183454", "EBAY_US")
            conds = await client.get_item_condition_policies("183454", "EBAY_US")
            items = await client.search_active_listings(
                "charizard 151", category_id="183454", limit=10
            )

        assert tree_id == "0"
        # Category tree ID should be cached across suggestions and aspects calls
        assert tree_route.call_count == 1
        assert len(suggestions) == 1
        assert aspects == [{"localizedAspectName": "Game"}]
        assert conds == {"itemConditionPolicies": []}
        assert items == [{"title": "Charizard ex"}]
        assert browse_route.calls[0].request.headers["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_US"

    @respx.mock
    async def test_api_error_and_401_retry(self, tmp_path: Path) -> None:
        settings = _make_settings(tmp_path, "sandbox")
        token_route = respx.post("https://api.sandbox.ebay.com/identity/v1/oauth2/token").mock(
            side_effect=[
                httpx.Response(200, json={"access_token": "stale-tok", "expires_in": 7200}),
                httpx.Response(200, json={"access_token": "fresh-tok", "expires_in": 7200}),
            ]
        )
        offer_route = respx.post(
            "https://api.sandbox.ebay.com/sell/inventory/v1/offer/off-1/publish"
        ).mock(
            side_effect=[
                httpx.Response(401, json={"errors": [{"message": "Invalid token"}]}),
                httpx.Response(
                    400,
                    content=json.dumps(
                        {
                            "errors": [
                                {
                                    "errorId": 25002,
                                    "message": "Invalid input",
                                    "longMessage": "Fulfillment policy is missing.",
                                }
                            ]
                        }
                    ).encode("utf-8"),
                ),
            ]
        )

        async with httpx.AsyncClient() as http_client:
            client = EbayClient(settings, http_client=http_client)
            with pytest.raises(EbayAPIError) as exc_info:
                await client.publish_offer("off-1")

        assert token_route.call_count == 2
        assert offer_route.call_count == 2
        assert exc_info.value.status_code == 400
        assert exc_info.value.message == "Fulfillment policy is missing."
        assert exc_info.value.errors[0]["errorId"] == 25002
