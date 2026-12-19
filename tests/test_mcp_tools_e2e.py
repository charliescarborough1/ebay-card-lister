"""End-to-end tests exercising all 12 MCP tools through FastMCP Client and HTTP routes."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import cv2
import httpx
import numpy as np
import pytest
import respx
from fastmcp import Client
from starlette.testclient import TestClient

from ebay_lister.config import POKEMON_CATEGORY_ID, Settings
from ebay_lister.server import create_mcp_server
from ebay_lister.tools import create_container


def _make_synthetic_card_jpeg(color: tuple[int, int, int] = (230, 210, 180)) -> bytes:
    """Create a 800x1000 dark-background photo containing a 2.5x3.5 light card."""
    canvas = np.full((1000, 800, 3), 22, dtype=np.uint8)
    # 350 x 490 card centered on dark mat (ratio 0.714)
    cv2.rectangle(canvas, (225, 255), (575, 745), color, -1)
    cv2.rectangle(canvas, (255, 295), (545, 515), (60, 110, 190), -1)
    cv2.putText(canvas, "PIKACHU", (265, 580), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (20, 20, 20), 2)
    ok, buf = cv2.imencode(".jpg", canvas, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
    assert ok
    return buf.tobytes()


def _extract_json_result(call_tool_result) -> dict | list:
    """Extract parsed JSON from a FastMCP CallToolResult."""
    if getattr(call_tool_result, "data", None) is not None and not isinstance(
        call_tool_result.data, list
    ):
        return call_tool_result.data
    text_blocks = [
        block.text for block in call_tool_result.content if getattr(block, "type", "") == "text"
    ]
    assert text_blocks
    return json.loads(text_blocks[0])


@pytest.mark.asyncio
async def test_full_mcp_workflow_end_to_end(tmp_path: Path) -> None:
    """Test phases 1-6 end-to-end: upload -> prep -> category/reqs -> comps -> draft -> publish."""
    settings = Settings(
        auth_enabled=False,
        storage_backend="local",
        local_storage_dir=tmp_path / "storage",
        cache_dir=tmp_path / "cache",
        ebay_env="sandbox",
        ebay_client_id="sbx-client",
        ebay_client_secret="sbx-secret",
        ebay_refresh_token="sbx-refresh",
        ebay_marketplace_id="EBAY_US",
        ebay_merchant_location_key="default",
        _env_file=None,
    )

    with respx.mock(assert_all_called=False) as mock:
        # eBay OAuth tokens (user + app)
        mock.post("https://api.sandbox.ebay.com/identity/v1/oauth2/token").mock(
            return_value=httpx.Response(
                200, json={"access_token": "tok-123", "expires_in": 7200}
            )
        )
        # Account API
        mock.get("https://api.sandbox.ebay.com/sell/account/v1/program/get_opted_in_programs").mock(
            return_value=httpx.Response(
                200, json={"programs": [{"programType": "SELLING_POLICY_MANAGEMENT"}]}
            )
        )
        mock.get("https://api.sandbox.ebay.com/sell/account/v1/fulfillment_policy").mock(
            return_value=httpx.Response(
                200,
                json={
                    "fulfillmentPolicies": [
                        {
                            "fulfillmentPolicyId": "fp-ese",
                            "name": "Standard Envelope",
                            "shippingOptions": [
                                {
                                    "shippingServices": [
                                        {"shippingServiceCode": "US_eBayStandardEnvelope"}
                                    ]
                                }
                            ],
                        },
                        {
                            "fulfillmentPolicyId": "fp-ga",
                            "name": "Ground Advantage",
                            "shippingOptions": [
                                {
                                    "shippingServices": [
                                        {"shippingServiceCode": "USPSGroundAdvantage"}
                                    ]
                                }
                            ],
                        },
                    ]
                },
            )
        )
        mock.get("https://api.sandbox.ebay.com/sell/account/v1/payment_policy").mock(
            return_value=httpx.Response(
                200, json={"paymentPolicies": [{"paymentPolicyId": "pp-1", "name": "Immediate"}]}
            )
        )
        mock.get("https://api.sandbox.ebay.com/sell/account/v1/return_policy").mock(
            return_value=httpx.Response(
                200, json={"returnPolicies": [{"returnPolicyId": "rp-1", "name": "No Returns"}]}
            )
        )
        # Inventory location
        mock.get("https://api.sandbox.ebay.com/sell/inventory/v1/location/default").mock(
            return_value=httpx.Response(
                200, json={"merchantLocationKey": "default", "merchantLocationStatus": "ENABLED"}
            )
        )
        # Taxonomy & Metadata
        mock.get(
            "https://api.sandbox.ebay.com/commerce/taxonomy/v1/get_default_category_tree_id"
        ).mock(return_value=httpx.Response(200, json={"categoryTreeId": "0"}))
        mock.get(
            "https://api.sandbox.ebay.com/commerce/taxonomy/v1/category_tree/0/get_category_suggestions"
        ).mock(
            return_value=httpx.Response(
                200,
                json={
                    "categorySuggestions": [
                        {
                            "category": {
                                "categoryId": POKEMON_CATEGORY_ID,
                                "categoryName": "CCG Individual Cards",
                            },
                            "categoryTreeNodeLevel": 4,
                        }
                    ]
                },
            )
        )
        mock.get(
            "https://api.sandbox.ebay.com/commerce/taxonomy/v1/category_tree/0/get_item_aspects_for_category"
        ).mock(
            return_value=httpx.Response(
                200,
                json={
                    "aspects": [
                        {
                            "localizedAspectName": "Game",
                            "aspectConstraint": {
                                "aspectRequired": True,
                                "aspectMode": "FREE_TEXT",
                                "itemToAspectCardinality": "SINGLE",
                            },
                        }
                    ]
                },
            )
        )
        mock.get(
            "https://api.sandbox.ebay.com/sell/metadata/v1/marketplace/EBAY_US/get_item_condition_policies"
        ).mock(
            return_value=httpx.Response(
                200,
                json={
                    "itemConditionPolicies": [
                        {
                            "categoryId": POKEMON_CATEGORY_ID,
                            "itemConditions": [
                                {
                                    "conditionId": "4000",
                                    "conditionDescription": "Ungraded",
                                    "conditionDescriptors": [
                                        {
                                            "conditionDescriptorId": "40001",
                                            "conditionDescriptorName": "Card Condition",
                                            "conditionDescriptorConstraint": {
                                                "conditionDescriptorRequired": True,
                                                "mode": "SELECTION_ONLY",
                                            },
                                            "conditionDescriptorValues": [
                                                {
                                                    "conditionDescriptorValueId": "400010",
                                                    "conditionDescriptorValueContent": [
                                                        "Near Mint or Better"
                                                    ],
                                                }
                                            ],
                                        }
                                    ],
                                }
                            ],
                        }
                    ]
                },
            )
        )
        # TCGCSV + eBay Browse
        mock.get("https://tcgcsv.com/tcgplayer/3/groups").mock(
            return_value=httpx.Response(
                200,
                json={
                    "success": True,
                    "results": [
                        {
                            "groupId": 3170,
                            "name": "SV04: Paradox Rift",
                            "abbreviation": "SV04",
                            "categoryId": 3,
                        }
                    ],
                },
            )
        )
        mock.get("https://tcgcsv.com/tcgplayer/3/3170/products").mock(
            return_value=httpx.Response(
                200,
                json={
                    "success": True,
                    "results": [
                        {
                            "productId": 5001,
                            "name": "Pikachu - 025/182",
                            "cleanName": "Pikachu 025 182",
                            "url": "https://www.tcgplayer.com/product/5001",
                            "extendedData": [{"name": "Number", "value": "025/182"}],
                        }
                    ],
                },
            )
        )
        mock.get("https://tcgcsv.com/tcgplayer/3/3170/prices").mock(
            return_value=httpx.Response(
                200,
                json={
                    "success": True,
                    "results": [
                        {
                            "productId": 5001,
                            "lowPrice": 7.50,
                            "midPrice": 9.00,
                            "marketPrice": 8.75,
                            "subTypeName": "Holofoil",
                        }
                    ],
                },
            )
        )
        mock.get("https://api.sandbox.ebay.com/buy/browse/v1/item_summary/search").mock(
            return_value=httpx.Response(
                200,
                json={
                    "itemSummaries": [
                        {
                            "title": "Pikachu 025/182 Paradox Rift Holo",
                            "price": {"value": "9.25", "currency": "USD"},
                            "itemWebUrl": "https://www.ebay.com/itm/1",
                        }
                    ]
                },
            )
        )
        # Media upload + Inventory + Offer + Publish
        mock.post(
            "https://apim.sandbox.ebay.com/commerce/media/v1_beta/image/create_image_from_file"
        ).mock(
            return_value=httpx.Response(
                201, json={"imageUrl": "https://i.ebayimg.com/images/g/test/s-l1600.jpg"}
            )
        )
        mock.put(
            "https://api.sandbox.ebay.com/sell/inventory/v1/inventory_item/PKM-SV04-025-001"
        ).mock(return_value=httpx.Response(204))
        mock.get("https://api.sandbox.ebay.com/sell/inventory/v1/offer").mock(
            return_value=httpx.Response(404, json={"errors": []})
        )
        mock.post("https://api.sandbox.ebay.com/sell/inventory/v1/offer").mock(
            return_value=httpx.Response(201, json={"offerId": "offer-999"})
        )
        mock.post("https://api.sandbox.ebay.com/sell/inventory/v1/offer/offer-999/publish").mock(
            return_value=httpx.Response(200, json={"listingId": "listing-777"})
        )

        container = create_container(settings)
        mcp = create_mcp_server(settings=settings, container=container)

        async with Client(mcp) as client:
            tools = await client.list_tools()
            tool_names = {t.name for t in tools}
            assert tool_names == {
                "setup_check",
                "get_upload_urls",
                "pull_drive_inbox",
                "prep_images",
                "suggest_category",
                "get_listing_requirements",
                "find_comps",
                "list_policies",
                "create_draft",
                "update_draft",
                "publish",
                "batch_status",
            }

            # 1. setup_check
            check = _extract_json_result(await client.call_tool("setup_check", {}))
            assert check["ok"] is True

            # 2. get_upload_urls + simulate uploading 2 photos (1 pair)
            slots_res = _extract_json_result(
                await client.call_tool("get_upload_urls", {"count": 2})
            )
            batch_id = slots_res["batch_id"]
            assert len(slots_res["slots"]) == 2
            card_jpg = _make_synthetic_card_jpeg()
            for slot in slots_res["slots"]:
                dest = Path(slot["upload_url"].removeprefix("file://"))
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(card_jpg)

            # 3. prep_images returns JSON summary + Image blocks
            prep_res = await client.call_tool("prep_images", {"batch_id": batch_id})
            image_blocks = [b for b in prep_res.content if getattr(b, "type", "") == "image"]
            assert len(image_blocks) == 2
            prep_summary = _extract_json_result(prep_res)
            assert prep_summary["returned_cards"] == 1
            card_id = prep_summary["cards"][0]["card_id"]
            assert prep_summary["cards"][0]["crop_failed"] is False

            # 4. suggest_category + get_listing_requirements + find_comps + list_policies
            cats = _extract_json_result(
                await client.call_tool("suggest_category", {"text": "Pokemon Pikachu"})
            )
            assert cats[0]["category_id"] == POKEMON_CATEGORY_ID

            reqs = _extract_json_result(
                await client.call_tool(
                    "get_listing_requirements", {"category_id": POKEMON_CATEGORY_ID}
                )
            )
            assert reqs["conditions"][0]["descriptors"][0]["descriptor_id"] == "40001"

            comps = _extract_json_result(
                await client.call_tool(
                    "find_comps",
                    {
                        "query": "Pikachu 025 Paradox Rift",
                        "category_id": POKEMON_CATEGORY_ID,
                        "set_hint": "SV04",
                        "card_number": "025/182",
                    },
                )
            )
            assert comps["suggested_price"] == 8.75
            assert comps["confidence"] == "high"

            policies = _extract_json_result(await client.call_tool("list_policies", {}))
            assert policies["resolved_presets"]["standard_envelope"] == "fp-ese"

            # 5. create_draft
            draft = _extract_json_result(
                await client.call_tool(
                    "create_draft",
                    {
                        "card": {
                            "batch_id": batch_id,
                            "card_id": card_id,
                            "domain": "pokemon",
                            "title": "2023 Pokemon Paradox Rift Pikachu 025/182 Holo",
                            "description": "Pikachu 025/182. Near Mint. See photos.",
                            "category_id": POKEMON_CATEGORY_ID,
                            "price": 8.75,
                            "is_graded": False,
                            "condition_enum": "USED_EXCELLENT",
                            "condition_descriptors": [{"name": "40001", "values": ["400010"]}],
                            "aspects": {"Game": ["Pokémon TCG"]},
                            "set_code": "SV04",
                            "card_number": "025",
                            "seq": 1,
                        }
                    },
                )
            )
            assert draft["sku"] == "PKM-SV04-025-001"
            assert draft["offer_id"] == "offer-999"
            assert draft["shipping_preset"] == "standard_envelope"

            # 6. publish with confirm=False must fail
            with pytest.raises(Exception, match="confirm=True"):
                await client.call_tool(
                    "publish",
                    {"offer_ids": ["offer-999"], "confirm": False, "batch_id": batch_id},
                )

            # 7. publish with confirm=True succeeds
            pub = _extract_json_result(
                await client.call_tool(
                    "publish",
                    {"offer_ids": ["offer-999"], "confirm": True, "batch_id": batch_id},
                )
            )
            assert pub["published_count"] == 1
            assert pub["results"][0]["listing_id"] == "listing-777"

            # 8. batch_status reflects published listing
            status = _extract_json_result(
                await client.call_tool("batch_status", {"batch_id": batch_id})
            )
            assert status["counts"]["published"] == 1
            assert status["cards"][0]["listing_id"] == "listing-777"

        await container.aclose()


def test_http_healthz_and_ebay_account_deletion_routes(tmp_path: Path) -> None:
    settings = Settings(
        auth_enabled=False,
        storage_backend="local",
        local_storage_dir=tmp_path / "storage",
        ebay_notification_verification_token="my-verify-token-32-chars-minimum",
        ebay_notification_endpoint_url="https://example.run.app/ebay/account-deletion",
        _env_file=None,
    )
    mcp = create_mcp_server(settings=settings)
    app = mcp.http_app(transport="streamable-http")

    with TestClient(app) as client:
        r = client.get("/healthz")
        assert r.status_code == 200
        assert r.json()["status"] == "ok"

        challenge = "abc123challenge"
        r2 = client.get("/ebay/account-deletion", params={"challenge_code": challenge})
        assert r2.status_code == 200
        expected = hashlib.sha256(
            f"{challenge}my-verify-token-32-chars-minimumhttps://example.run.app/ebay/account-deletion".encode()
        ).hexdigest()
        assert r2.json()["challengeResponse"] == expected

        r3 = client.post("/ebay/account-deletion", json={"metadata": {"topic": "TEST"}})
        assert r3.status_code == 200
        assert r3.json()["status"] == "acknowledged"
