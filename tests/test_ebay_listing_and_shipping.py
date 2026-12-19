"""Tests for SKU generation, shipping presets, requirements caching, and ListingService."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

import httpx
import pytest
import respx

from ebay_lister.config import Settings
from ebay_lister.ebay import (
    EbayAPIError,
    EbayClient,
    ListingRequirementsService,
    ListingService,
    generate_sku,
    select_shipping_preset,
)
from ebay_lister.models import (
    BatchManifest,
    CardDomain,
    CardDraftInput,
    CardStatus,
    ConditionDescriptorInput,
    ManifestCard,
    ShippingPreset,
)


class InMemoryStorage:
    """Minimal storage double matching expected read_bytes/write_bytes/manifest semantics."""

    backend_name = "local"

    def __init__(self, healthy: bool = True) -> None:
        self.files: dict[str, bytes] = {}
        self.healthy = healthy

    async def health_check(self) -> bool:
        return self.healthy

    async def exists(self, path: str) -> bool:
        return path in self.files

    async def read_bytes(self, path: str) -> bytes:
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]

    async def write_bytes(
        self, path: str, data: bytes, content_type: str = "application/octet-stream"
    ) -> str:
        self.files[path] = data
        return path

    def seed_manifest(self, manifest: BatchManifest) -> None:
        self.files[f"batches/{manifest.batch_id}/manifest.json"] = (
            manifest.model_dump_json(indent=2).encode("utf-8")
        )

    def get_manifest(self, batch_id: str) -> BatchManifest:
        raw = self.files[f"batches/{batch_id}/manifest.json"]
        return BatchManifest.model_validate_json(raw.decode("utf-8"))


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        ebay_env="sandbox",
        ebay_client_id="client-id",
        ebay_client_secret="client-secret",
        ebay_refresh_token="refresh-token",
        ebay_marketplace_id="EBAY_US",
        ebay_merchant_location_key="default",
        cache_dir=tmp_path / "cache",
        auth_enabled=False,
    )


def _mock_token_endpoint() -> None:
    respx.post("https://api.sandbox.ebay.com/identity/v1/oauth2/token").mock(
        return_value=httpx.Response(200, json={"access_token": "tok-123", "expires_in": 7200})
    )


def _mock_policies_endpoints() -> None:
    respx.get(
        "https://api.sandbox.ebay.com/sell/account/v1/fulfillment_policy",
        params={"marketplace_id": "EBAY_US"},
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                "fulfillmentPolicies": [
                    {
                        "fulfillmentPolicyId": "fp-ese",
                        "name": "Standard Envelope Singles",
                        "description": "Under $20 raw cards",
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
                        "name": "USPS Ground Advantage Bubble",
                        "description": "Tracked bubble mailer",
                        "shippingOptions": [
                            {
                                "shippingServices": [
                                    {"shippingServiceCode": "US_USPSGroundAdvantage"}
                                ]
                            }
                        ],
                    },
                    {
                        "fulfillmentPolicyId": "fp-ins",
                        "name": "USPS Ground Advantage Insured",
                        "description": "Insured high value cards",
                        "shippingOptions": [
                            {
                                "shippingServices": [
                                    {"shippingServiceCode": "US_USPSGroundAdvantage"}
                                ]
                            }
                        ],
                    },
                ]
            },
        )
    )
    respx.get(
        "https://api.sandbox.ebay.com/sell/account/v1/payment_policy",
        params={"marketplace_id": "EBAY_US"},
    ).mock(
        return_value=httpx.Response(
            200,
            json={"paymentPolicies": [{"paymentPolicyId": "pp-1", "name": "Immediate Pay"}]},
        )
    )
    respx.get(
        "https://api.sandbox.ebay.com/sell/account/v1/return_policy",
        params={"marketplace_id": "EBAY_US"},
    ).mock(
        return_value=httpx.Response(
            200,
            json={"returnPolicies": [{"returnPolicyId": "rp-1", "name": "30 Day Returns"}]},
        )
    )


def _mock_requirements_endpoints(category_id: str = "183454") -> tuple[respx.Route, respx.Route]:
    respx.get(
        "https://api.sandbox.ebay.com/commerce/taxonomy/v1/get_default_category_tree_id",
        params={"marketplace_id": "EBAY_US"},
    ).mock(return_value=httpx.Response(200, json={"categoryTreeId": "0"}))

    aspects_route = respx.get(
        "https://api.sandbox.ebay.com/commerce/taxonomy/v1/category_tree/0/get_item_aspects_for_category",
        params={"category_id": category_id},
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                "aspects": [
                    {
                        "localizedAspectName": "Game",
                        "aspectConstraint": {
                            "aspectRequired": True,
                            "aspectUsage": "RECOMMENDED",
                            "aspectMode": "SELECTION_ONLY",
                            "itemToAspectCardinality": "SINGLE",
                        },
                        "aspectValues": [{"localizedValue": "Pokémon TCG"}],
                    },
                    {
                        "localizedAspectName": "Card Name",
                        "aspectConstraint": {
                            "aspectRequired": False,
                            "aspectUsage": "RECOMMENDED",
                            "aspectMode": "FREE_TEXT",
                            "itemToAspectCardinality": "SINGLE",
                        },
                        "aspectValues": [],
                    },
                ]
            },
        )
    )

    conditions_route = respx.get(
        "https://api.sandbox.ebay.com/sell/metadata/v1/marketplace/EBAY_US/get_item_condition_policies",
        params={"filter": f"categoryIds:{category_id}"},
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                "itemConditionPolicies": [
                    {
                        "categoryId": category_id,
                        "itemConditions": [
                            {
                                "conditionId": "2750",
                                "conditionDescription": "Graded",
                                "conditionDescriptors": [
                                    {
                                        "conditionDescriptorId": "27501",
                                        "conditionDescriptorName": "Professional Grader",
                                        "conditionDescriptorConstraint": {
                                            "mode": "SELECTION_ONLY",
                                            "usage": "REQUIRED",
                                        },
                                        "conditionDescriptorValues": [
                                            {
                                                "conditionDescriptorValueId": "275010",
                                                "conditionDescriptorValueName": "PSA",
                                            }
                                        ],
                                    }
                                ],
                            },
                            {
                                "conditionId": "4000",
                                "conditionDescription": "Ungraded",
                                "conditionDescriptors": [
                                    {
                                        "conditionDescriptorId": "40001",
                                        "conditionDescriptorName": "Card Condition",
                                        "conditionDescriptorConstraint": {
                                            "mode": "SELECTION_ONLY",
                                            "usage": "REQUIRED",
                                        },
                                        "conditionDescriptorValues": [
                                            {
                                                "conditionDescriptorValueId": "400010",
                                                "conditionDescriptorValueName": (
                                                    "Near Mint or Better"
                                                ),
                                            }
                                        ],
                                    }
                                ],
                            },
                        ],
                    }
                ]
            },
        )
    )
    return aspects_route, conditions_route


class TestSkuAndShippingRules:
    def test_generate_sku_pokemon_and_sports(self) -> None:
        pkm = generate_sku(CardDomain.POKEMON, "sv3.5", "199/165", seq=4)
        assert pkm == "PKM-SV3-5-199-165-004"
        assert re.fullmatch(r"[A-Z0-9-]+", pkm)

        spt = generate_sku(CardDomain.SPORTS, "Topps Chrome", "RA-12", seq=12, year="2024")
        assert spt == "SPT-2024-TOPPS-CHROME-RA-12-012"
        assert re.fullmatch(r"[A-Z0-9-]+", spt)

    def test_generate_sku_max_length_50_preserves_sequence(self) -> None:
        long_set = "A" * 80
        sku = generate_sku(CardDomain.SPORTS, long_set, "12345", seq=7, year="2024")
        assert len(sku) <= 50
        assert sku.endswith("-007")
        assert re.fullmatch(r"[A-Z0-9-]+", sku)

    def test_select_shipping_preset_rules(self, tmp_path: Path) -> None:
        settings = _make_settings(tmp_path)

        # Raw < $20 -> Standard Envelope
        assert (
            select_shipping_preset(5.00, is_graded=False, settings=settings)
            == ShippingPreset.STANDARD_ENVELOPE
        )
        assert (
            select_shipping_preset(19.99, is_graded=False, settings=settings)
            == ShippingPreset.STANDARD_ENVELOPE
        )

        # Raw >= $20 and < $100 -> Ground Advantage
        assert (
            select_shipping_preset(20.00, is_graded=False, settings=settings)
            == ShippingPreset.GROUND_ADVANTAGE
        )
        assert (
            select_shipping_preset(99.99, is_graded=False, settings=settings)
            == ShippingPreset.GROUND_ADVANTAGE
        )

        # Graded < $20 -> Ground Advantage (no standard envelope for slabs)
        assert (
            select_shipping_preset(12.50, is_graded=True, settings=settings)
            == ShippingPreset.GROUND_ADVANTAGE
        )

        # >= $100 (raw or graded) -> Ground Advantage Insured
        assert (
            select_shipping_preset(100.00, is_graded=False, settings=settings)
            == ShippingPreset.GROUND_ADVANTAGE_INSURED
        )
        assert (
            select_shipping_preset(250.00, is_graded=True, settings=settings)
            == ShippingPreset.GROUND_ADVANTAGE_INSURED
        )


class TestListingRequirementsService:
    @respx.mock
    async def test_suggest_category_and_cached_requirements(self, tmp_path: Path) -> None:
        settings = _make_settings(tmp_path)
        _mock_token_endpoint()
        aspects_route, conditions_route = _mock_requirements_endpoints("183454")
        respx.get(
            "https://api.sandbox.ebay.com/commerce/taxonomy/v1/category_tree/0/get_category_suggestions",
            params={"q": "Charizard ex"},
        ).mock(
            return_value=httpx.Response(
                200,
                json={
                    "categorySuggestions": [
                        {
                            "category": {
                                "categoryId": "183454",
                                "categoryName": "CCG Individual Cards",
                            },
                            "categoryTreeNodeLevel": 4,
                            "categoryTreeNodeAncestors": [
                                {"categoryName": "Collectible Card Games"}
                            ],
                        }
                    ]
                },
            )
        )

        async with httpx.AsyncClient() as http_client:
            client = EbayClient(settings, http_client=http_client)
            svc = ListingRequirementsService(settings, client)

            suggestions = await svc.suggest_category("Charizard ex")
            assert len(suggestions) == 1
            assert suggestions[0].category_id == "183454"
            assert suggestions[0].ancestors == ["Collectible Card Games"]

            # First fetch hits API
            req1 = await svc.get_listing_requirements("183454")
            assert req1.cached is False
            assert [a.name for a in req1.required_aspects] == ["Game"]
            assert [a.name for a in req1.recommended_aspects] == ["Card Name"]
            assert len(req1.conditions) == 2
            assert req1.conditions[1].condition_id == "4000"
            assert req1.conditions[1].descriptors[0].descriptor_id == "40001"
            assert req1.conditions[1].descriptors[0].values[0].value_id == "400010"
            assert aspects_route.call_count == 1
            assert conditions_route.call_count == 1

            # Second fetch hits memory cache
            req2 = await svc.get_listing_requirements("183454")
            assert req2.cached is True
            assert aspects_route.call_count == 1

            # Fresh service hits disk cache (no extra API call)
            svc2 = ListingRequirementsService(settings, client)
            req3 = await svc2.get_listing_requirements("183454")
            assert req3.cached is True
            assert aspects_route.call_count == 1

            # force_refresh bypasses cache
            req4 = await svc2.get_listing_requirements("183454", force_refresh=True)
            assert req4.cached is False
            assert aspects_route.call_count == 2

            # Expired disk cache (>24h) refetches
            cache_file = settings.cache_dir / "requirements_EBAY_US_183454.json"
            payload = json.loads(cache_file.read_text(encoding="utf-8"))
            payload["cached_at"] = time.time() - (25 * 3600)
            cache_file.write_text(json.dumps(payload), encoding="utf-8")

            svc3 = ListingRequirementsService(settings, client)
            req5 = await svc3.get_listing_requirements("183454")
            assert req5.cached is False
            assert aspects_route.call_count == 3


class TestListingService:
    @respx.mock
    async def test_setup_check_and_policy_overrides(self, tmp_path: Path) -> None:
        settings = _make_settings(tmp_path)
        _mock_token_endpoint()
        _mock_policies_endpoints()
        respx.get(
            "https://api.sandbox.ebay.com/sell/account/v1/program/get_opted_in_programs"
        ).mock(
            return_value=httpx.Response(
                200, json={"programs": [{"programType": "SELLING_POLICY_MANAGEMENT"}]}
            )
        )
        respx.get("https://api.sandbox.ebay.com/sell/inventory/v1/location/default").mock(
            return_value=httpx.Response(200, json={"merchantLocationKey": "default"})
        )

        storage = InMemoryStorage(healthy=True)
        async with httpx.AsyncClient() as http_client:
            client = EbayClient(settings, http_client=http_client)
            svc = ListingService(settings, client)

            check = await svc.setup_check(storage)
            assert check.ok is True
            assert check.token_valid is True
            assert check.business_policies_opted_in is True
            assert check.fulfillment_policies_count == 3
            assert check.inventory_location_exists is True
            assert check.storage_ok is True
            assert check.issues == []

            policies = await svc.list_policies()
            assert policies.resolved_presets["standard_envelope"] == "fp-ese"
            assert policies.resolved_presets["ground_advantage"] == "fp-ga"
            assert policies.resolved_presets["ground_advantage_insured"] == "fp-ins"
            assert policies.resolved_presets["payment"] == "pp-1"
            assert policies.resolved_presets["return"] == "rp-1"

        # Explicit settings overrides win over auto-discovery
        settings_override = settings.model_copy(
            update={"ebay_fulfillment_policy_standard_envelope_id": "fp-override"}
        )
        async with httpx.AsyncClient() as http_client:
            client = EbayClient(settings_override, http_client=http_client)
            svc = ListingService(settings_override, client)
            policies = await svc.list_policies()
            assert policies.resolved_presets["standard_envelope"] == "fp-override"

    @respx.mock
    async def test_create_draft_idempotency_and_guardrails(self, tmp_path: Path) -> None:
        settings = _make_settings(tmp_path)
        _mock_token_endpoint()
        _mock_policies_endpoints()
        _mock_requirements_endpoints("183454")

        storage = InMemoryStorage()
        storage.files["batches/b1/cropped/c1_front.jpg"] = b"front-bytes"
        storage.files["batches/b1/cropped/c1_back.jpg"] = b"back-bytes"
        storage.seed_manifest(
            BatchManifest(
                batch_id="b1",
                cards=[
                    ManifestCard(
                        card_id="c1",
                        raw_front="batches/b1/raw/01.jpg",
                        cropped_front="batches/b1/cropped/c1_front.jpg",
                        cropped_back="batches/b1/cropped/c1_back.jpg",
                    ),
                    ManifestCard(
                        card_id="c2",
                        raw_front="batches/b1/raw/02.jpg",
                        sku="PKM-SV3PT5-199-001",
                    ),
                ],
            )
        )

        respx.post(
            "https://apim.sandbox.ebay.com/commerce/media/v1_beta/image/create_image_from_file"
        ).mock(
            side_effect=[
                httpx.Response(201, json={"imageUrl": "https://img/1.jpg"}),
                httpx.Response(201, json={"imageUrl": "https://img/2.jpg"}),
                httpx.Response(201, json={"imageUrl": "https://img/1.jpg"}),
                httpx.Response(201, json={"imageUrl": "https://img/2.jpg"}),
            ]
        )
        inv_route = respx.put(
            "https://api.sandbox.ebay.com/sell/inventory/v1/inventory_item/PKM-SV3PT5-199-002"
        ).mock(return_value=httpx.Response(204))

        offers_by_sku_route = respx.get(
            "https://api.sandbox.ebay.com/sell/inventory/v1/offer",
            params={"sku": "PKM-SV3PT5-199-002"},
        ).mock(
            side_effect=[
                # First run: no existing offer
                httpx.Response(404, json={"errors": [{"message": "Not found"}]}),
                # Second run: unpublished offer already exists
                httpx.Response(
                    200,
                    json={"offers": [{"offerId": "off-100", "status": "UNPUBLISHED"}]},
                ),
            ]
        )
        create_offer_route = respx.post(
            "https://api.sandbox.ebay.com/sell/inventory/v1/offer"
        ).mock(return_value=httpx.Response(201, json={"offerId": "off-100"}))
        update_offer_route = respx.put(
            "https://api.sandbox.ebay.com/sell/inventory/v1/offer/off-100"
        ).mock(return_value=httpx.Response(204))

        async with httpx.AsyncClient() as http_client:
            client = EbayClient(settings, http_client=http_client)
            svc = ListingService(settings, client)

            # SKU collision with card c2 must be rejected
            colliding = CardDraftInput(
                batch_id="b1",
                card_id="c1",
                domain=CardDomain.POKEMON,
                title="Charizard ex #199",
                description="Near mint",
                category_id="183454",
                price=80.0,
                set_code="sv3pt5",
                card_number="199",
                seq=1,
            )
            with pytest.raises(ValueError, match="already assigned"):
                await svc.create_draft(colliding, storage)

            # Valid draft (>= $75 triggers high_value_review, missing Game triggers warning/flag)
            card_input = CardDraftInput(
                batch_id="b1",
                card_id="c1",
                domain=CardDomain.POKEMON,
                title="Charizard ex 199/165 SIR",
                description="Near mint condition. See photos. Ships in bubble mailer.",
                category_id="183454",
                price=85.00,
                is_graded=False,
                condition_enum="USED_VERY_GOOD",
                condition_descriptors=[
                    ConditionDescriptorInput(name="40001", values=["400010"])
                ],
                aspects={},  # Missing required 'Game'
                set_code="sv3pt5",
                card_number="199",
                seq=2,
            )

            result1 = await svc.create_draft(card_input, storage)
            assert result1.sku == "PKM-SV3PT5-199-002"
            assert result1.offer_id == "off-100"
            assert result1.shipping_preset == ShippingPreset.GROUND_ADVANTAGE
            assert result1.fulfillment_policy_id == "fp-ga"
            assert result1.image_urls == ["https://img/1.jpg", "https://img/2.jpg"]
            assert "high_value_review" in result1.flags
            assert "missing_required_aspects" in result1.flags
            assert any("Game" in w for w in result1.warnings)
            assert create_offer_route.call_count == 1
            assert update_offer_route.call_count == 0

            # Verify numeric conditionDescriptors sent in inventory payload
            inv_body = json.loads(inv_route.calls[0].request.content.decode("utf-8"))
            assert inv_body["conditionDescriptors"] == [{"name": "40001", "values": ["400010"]}]

            # Rerun same card -> idempotently calls update_offer, not create_offer
            result2 = await svc.create_draft(card_input, storage)
            assert result2.offer_id == "off-100"
            assert offers_by_sku_route.call_count == 2
            assert create_offer_route.call_count == 1
            assert update_offer_route.call_count == 1

            manifest = storage.get_manifest("b1")
            c1 = manifest.get_card("c1")
            assert c1 is not None
            assert c1.status == CardStatus.DRAFTED
            assert c1.offer_id == "off-100"
            assert c1.shipping_preset == ShippingPreset.GROUND_ADVANTAGE

    @respx.mock
    async def test_update_draft_recomputes_shipping_and_updates_inventory(
        self, tmp_path: Path
    ) -> None:
        settings = _make_settings(tmp_path)
        _mock_token_endpoint()
        _mock_policies_endpoints()

        storage = InMemoryStorage()
        storage.seed_manifest(
            BatchManifest(
                batch_id="b2",
                cards=[
                    ManifestCard(
                        card_id="c1",
                        raw_front="batches/b2/raw/01.jpg",
                        sku="PKM-SV1-001-001",
                        offer_id="off-1",
                        title="Old Title",
                        price=10.0,
                        shipping_preset=ShippingPreset.STANDARD_ENVELOPE,
                        status=CardStatus.DRAFTED,
                    )
                ],
            )
        )

        respx.get(
            "https://api.sandbox.ebay.com/sell/inventory/v1/offer",
            params={"sku": "PKM-SV1-001-001"},
        ).mock(
            return_value=httpx.Response(
                200,
                json={
                    "offers": [
                        {
                            "offerId": "off-1",
                            "sku": "PKM-SV1-001-001",
                            "status": "UNPUBLISHED",
                            "availableQuantity": 1,
                            "categoryId": "183454",
                            "listingDescription": "Old desc",
                            "listingPolicies": {"fulfillmentPolicyId": "fp-ese"},
                            "pricingSummary": {"price": {"value": "10.00", "currency": "USD"}},
                        }
                    ]
                },
            )
        )
        update_offer_route = respx.put(
            "https://api.sandbox.ebay.com/sell/inventory/v1/offer/off-1"
        ).mock(return_value=httpx.Response(204))
        inv_route = respx.put(
            "https://api.sandbox.ebay.com/sell/inventory/v1/inventory_item/PKM-SV1-001-001"
        ).mock(return_value=httpx.Response(204))

        async with httpx.AsyncClient() as http_client:
            client = EbayClient(settings, http_client=http_client)
            svc = ListingService(settings, client)

            # Price-only update crossing >= $100 threshold switches policy to fp-ins
            # and does NOT call create_or_replace_inventory_item
            res1 = await svc.update_draft(
                "PKM-SV1-001-001",
                {"price": 120.0},
                storage=storage,
                batch_id="b2",
            )
            assert res1["shipping_preset"] == "ground_advantage_insured"
            assert inv_route.call_count == 0
            offer_body1 = json.loads(update_offer_route.calls[0].request.content.decode("utf-8"))
            assert offer_body1["listingPolicies"]["fulfillmentPolicyId"] == "fp-ins"
            assert offer_body1["pricingSummary"]["price"]["value"] == "120.00"

            # Product update (title + description) updates both offer and inventory item
            await svc.update_draft(
                "PKM-SV1-001-001",
                {"title": "New Title", "description": "Updated desc"},
                storage=storage,
                batch_id="b2",
            )
            assert inv_route.call_count == 1
            inv_body = json.loads(inv_route.calls[0].request.content.decode("utf-8"))
            assert inv_body["product"]["title"] == "New Title"
            assert inv_body["product"]["description"] == "Updated desc"

            manifest_card = storage.get_manifest("b2").get_card("c1")
            assert manifest_card is not None
            assert manifest_card.title == "New Title"
            assert manifest_card.price == 120.0
            assert "high_value_review" in manifest_card.flags

    @respx.mock
    async def test_publish_guard_and_partial_failure_continuation(
        self, tmp_path: Path
    ) -> None:
        settings = _make_settings(tmp_path)
        _mock_token_endpoint()

        storage = InMemoryStorage()
        storage.seed_manifest(
            BatchManifest(
                batch_id="b3",
                cards=[
                    ManifestCard(
                        card_id="c1",
                        raw_front="f1.jpg",
                        sku="SKU-1",
                        offer_id="off-1",
                        status=CardStatus.DRAFTED,
                    ),
                    ManifestCard(
                        card_id="c2",
                        raw_front="f2.jpg",
                        sku="SKU-2",
                        offer_id="off-2",
                        status=CardStatus.DRAFTED,
                    ),
                    ManifestCard(
                        card_id="c3",
                        raw_front="f3.jpg",
                        sku="SKU-3",
                        offer_id="off-3",
                        status=CardStatus.DRAFTED,
                    ),
                ],
            )
        )

        respx.post(
            "https://api.sandbox.ebay.com/sell/inventory/v1/offer/off-1/publish"
        ).mock(return_value=httpx.Response(200, json={"listingId": "lst-1"}))
        respx.post(
            "https://api.sandbox.ebay.com/sell/inventory/v1/offer/off-2/publish"
        ).mock(
            return_value=httpx.Response(
                400, json={"errors": [{"longMessage": "Missing required aspect"}]}
            )
        )
        respx.post(
            "https://api.sandbox.ebay.com/sell/inventory/v1/offer/off-3/publish"
        ).mock(return_value=httpx.Response(200, json={"listingId": "lst-3"}))

        async with httpx.AsyncClient() as http_client:
            client = EbayClient(settings, http_client=http_client)
            svc = ListingService(settings, client)

            # confirm=False must reject without calling API
            with pytest.raises(ValueError, match="confirm=True"):
                await svc.publish(["off-1"], confirm=False, storage=storage, batch_id="b3")

            # confirm=True publishes off-1, records failure on off-2, continues to off-3
            pub_result = await svc.publish(
                ["off-1", "off-2", "off-3"],
                confirm=True,
                storage=storage,
                batch_id="b3",
            )

        assert pub_result.published_count == 2
        assert pub_result.failed_count == 1
        assert pub_result.results[0].published is True
        assert pub_result.results[0].listing_id == "lst-1"
        assert pub_result.results[1].published is False
        assert "Missing required aspect" in (pub_result.results[1].error or "")
        assert pub_result.results[2].published is True
        assert pub_result.results[2].listing_id == "lst-3"

        manifest = storage.get_manifest("b3")
        assert manifest.get_card("c1").status == CardStatus.PUBLISHED  # type: ignore[union-attr]
        assert manifest.get_card("c1").listing_id == "lst-1"  # type: ignore[union-attr]
        assert manifest.get_card("c2").status == CardStatus.FAILED  # type: ignore[union-attr]
        assert "Missing required aspect" in (manifest.get_card("c2").error or "")  # type: ignore[union-attr]
        assert manifest.get_card("c3").status == CardStatus.PUBLISHED  # type: ignore[union-attr]
        assert manifest.get_card("c3").listing_id == "lst-3"  # type: ignore[union-attr]

    @respx.mock
    async def test_create_draft_records_failed_status_on_ebay_error(
        self, tmp_path: Path
    ) -> None:
        settings = _make_settings(tmp_path)
        _mock_token_endpoint()
        _mock_requirements_endpoints("183454")

        storage = InMemoryStorage()
        storage.files["batches/b4/cropped/c1_front.jpg"] = b"img"
        storage.seed_manifest(
            BatchManifest(
                batch_id="b4",
                cards=[
                    ManifestCard(
                        card_id="c1",
                        raw_front="batches/b4/raw/01.jpg",
                        cropped_front="batches/b4/cropped/c1_front.jpg",
                    )
                ],
            )
        )

        respx.post(
            "https://apim.sandbox.ebay.com/commerce/media/v1_beta/image/create_image_from_file"
        ).mock(
            return_value=httpx.Response(
                500, json={"errors": [{"message": "EPS upload failed"}]}
            )
        )

        async with httpx.AsyncClient() as http_client:
            client = EbayClient(settings, http_client=http_client)
            svc = ListingService(settings, client)

            card_input = CardDraftInput(
                batch_id="b4",
                card_id="c1",
                domain=CardDomain.POKEMON,
                title="Pikachu",
                description="Clean card",
                category_id="183454",
                price=5.0,
                aspects={"Game": ["Pokémon TCG"]},
                set_code="sv1",
                card_number="25",
            )
            with pytest.raises(EbayAPIError):
                await svc.create_draft(card_input, storage)

        card = storage.get_manifest("b4").get_card("c1")
        assert card is not None
        assert card.status == CardStatus.FAILED
        assert "EPS upload failed" in (card.error or "")
