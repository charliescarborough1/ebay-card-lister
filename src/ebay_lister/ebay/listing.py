"""SKU generation, shipping policy selection, and draft/publish listing services."""

from __future__ import annotations

import inspect
import logging
import re
from pathlib import Path
from typing import Any

from ebay_lister.config import Settings
from ebay_lister.ebay.client import EbayAPIError, EbayClient
from ebay_lister.ebay.requirements import ListingRequirementsService
from ebay_lister.models import (
    BatchManifest,
    CardDomain,
    CardDraftInput,
    CardStatus,
    ConditionDescriptorInput,
    DraftResult,
    ManifestCard,
    PoliciesResult,
    PolicySummary,
    PublishCardResult,
    PublishResult,
    SetupCheckResult,
    ShippingPreset,
)

logger = logging.getLogger(__name__)

_MAX_SKU_LENGTH = 50
_MAX_TITLE_LENGTH = 80
_INVENTORY_UPDATE_FIELDS = frozenset(
    {
        "title",
        "description",
        "aspects",
        "image_urls",
        "condition_enum",
        "condition_descriptors",
        "quantity",
    }
)


def _sanitize_sku_segment(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "-", value.strip().upper())
    return re.sub(r"-{2,}", "-", cleaned).strip("-")


def generate_sku(
    domain: CardDomain,
    set_code: str,
    card_number: str,
    seq: int = 1,
    year: str = "",
) -> str:
    """Generate a deterministic, sanitized eBay SKU (max 50 chars).

    - Pokémon: ``PKM-<SET>-<NUMBER>-<SEQ:03d>``
    - Sports:  ``SPT-<YEAR>-<SET>-<NUMBER>-<SEQ:03d>``
    """
    if domain == CardDomain.POKEMON:
        prefix = "PKM"
        raw_parts = [set_code, card_number]
    else:
        prefix = "SPT"
        raw_parts = [year, set_code, card_number]

    parts = [_sanitize_sku_segment(part) for part in raw_parts]
    parts = [part for part in parts if part]
    if not parts:
        parts = ["CARD"]

    stem = "-".join([prefix, *parts])
    suffix = f"-{seq:03d}"

    if len(stem) + len(suffix) > _MAX_SKU_LENGTH:
        max_stem_len = max(len(prefix), _MAX_SKU_LENGTH - len(suffix))
        stem = stem[:max_stem_len].rstrip("-")

    return f"{stem}{suffix}"


def select_shipping_preset(
    price: float,
    is_graded: bool,
    settings: Settings,
) -> ShippingPreset:
    """Select the shipping preset from card price, graded status, and thresholds."""
    if price >= settings.insured_min_price:
        return ShippingPreset.GROUND_ADVANTAGE_INSURED
    if not is_graded and price < settings.standard_envelope_max_price:
        return ShippingPreset.STANDARD_ENVELOPE
    return ShippingPreset.GROUND_ADVANTAGE


async def _maybe_await(result: Any) -> Any:
    if inspect.isawaitable(result):
        return await result
    return result


def _manifest_object_path(batch_id: str) -> str:
    return f"batches/{batch_id}/manifest.json"


async def _storage_health_check(storage: Any) -> tuple[str, bool]:
    if storage is None:
        return "", False

    backend_name = str(
        getattr(storage, "backend_name", None)
        or getattr(storage, "backend", None)
        or type(storage).__name__
    )

    try:
        for method_name in ("health_check", "check_health", "ping"):
            method = getattr(storage, method_name, None)
            if callable(method):
                return backend_name, bool(await _maybe_await(method()))

        for method_name in ("exists", "list_files", "list_objects"):
            method = getattr(storage, method_name, None)
            if callable(method):
                await _maybe_await(method(""))
                return backend_name, True
    except Exception as exc:
        logger.warning("Storage health check failed: %s", exc)
        return backend_name, False

    return backend_name, True


async def _storage_read_bytes(storage: Any, path: str) -> bytes:
    if storage is None:
        raise RuntimeError("Storage backend is required to read files.")

    for method_name in ("read_bytes", "download_bytes", "get_bytes", "read"):
        method = getattr(storage, method_name, None)
        if callable(method):
            data = await _maybe_await(method(path))
            if isinstance(data, str):
                return data.encode("utf-8")
            return bytes(data)

    raise AttributeError(
        f"Storage object {type(storage).__name__} does not implement read_bytes."
    )


async def _storage_load_manifest(storage: Any, batch_id: str) -> BatchManifest | None:
    if storage is None or not batch_id:
        return None

    for method_name in ("load_manifest", "get_manifest"):
        method = getattr(storage, method_name, None)
        if callable(method):
            try:
                manifest = await _maybe_await(method(batch_id))
            except FileNotFoundError:
                return None
            if manifest is None:
                return None
            if isinstance(manifest, BatchManifest):
                return manifest
            if isinstance(manifest, dict):
                return BatchManifest.model_validate(manifest)
            return BatchManifest.model_validate_json(manifest)

    manifest_path = _manifest_object_path(batch_id)
    exists_fn = getattr(storage, "exists", None)
    if callable(exists_fn):
        if not await _maybe_await(exists_fn(manifest_path)):
            return None

    try:
        raw = await _storage_read_bytes(storage, manifest_path)
    except FileNotFoundError:
        return None
    except Exception as exc:
        logger.debug("Could not load manifest for batch %s: %s", batch_id, exc)
        return None

    return BatchManifest.model_validate_json(raw.decode("utf-8"))


async def _storage_save_manifest(storage: Any, manifest: BatchManifest) -> None:
    if storage is None:
        return

    manifest.touch()
    for method_name in ("save_manifest", "put_manifest"):
        method = getattr(storage, method_name, None)
        if callable(method):
            await _maybe_await(method(manifest))
            return

    manifest_path = _manifest_object_path(manifest.batch_id)
    payload_text = manifest.model_dump_json(indent=2)
    payload_bytes = payload_text.encode("utf-8")

    write_bytes = getattr(storage, "write_bytes", None)
    if callable(write_bytes):
        try:
            await _maybe_await(
                write_bytes(manifest_path, payload_bytes, content_type="application/json")
            )
        except TypeError:
            await _maybe_await(write_bytes(manifest_path, payload_bytes))
        return

    for method_name in ("write_text", "put_text", "upload_bytes"):
        method = getattr(storage, method_name, None)
        if callable(method):
            data = payload_text if "text" in method_name else payload_bytes
            await _maybe_await(method(manifest_path, data))
            return


def _extract_shipping_services(policy: dict[str, Any]) -> list[str]:
    services: list[str] = []
    for option in policy.get("shippingOptions", []) or []:
        if not isinstance(option, dict):
            continue
        for svc in option.get("shippingServices", []) or []:
            if isinstance(svc, dict) and svc.get("shippingServiceCode"):
                services.append(str(svc["shippingServiceCode"]))
    return services


def _policy_text(policy: PolicySummary) -> str:
    return f"{policy.name} {policy.description or ''}".lower()


def _resolve_fulfillment_presets(
    fulfillment_policies: list[PolicySummary],
    settings: Settings,
) -> dict[str, str | None]:
    standard_id: str | None = settings.ebay_fulfillment_policy_standard_envelope_id or None
    insured_id: str | None = settings.ebay_fulfillment_policy_insured_id or None
    ground_id: str | None = settings.ebay_fulfillment_policy_ground_advantage_id or None

    if standard_id is None:
        for policy in fulfillment_policies:
            services_lower = [s.lower() for s in policy.shipping_services]
            text = _policy_text(policy)
            name_tokens = policy.name.lower().split()
            if (
                "us_ebaystandardenvelope" in services_lower
                or "standard envelope" in text
                or "ese" in name_tokens
            ):
                standard_id = policy.policy_id
                break

    if insured_id is None:
        for policy in fulfillment_policies:
            if policy.policy_id == standard_id:
                continue
            text = _policy_text(policy)
            if "insured" in text or "insurance" in text or "signature" in text:
                insured_id = policy.policy_id
                break

    if ground_id is None:
        for policy in fulfillment_policies:
            if policy.policy_id in {standard_id, insured_id}:
                continue
            services_lower = [s.lower() for s in policy.shipping_services]
            text = _policy_text(policy)
            if (
                "us_uspsgroundadvantage" in services_lower
                or "us_uspsfirstclass" in services_lower
                or "ground advantage" in text
                or "bubble" in text
                or "first class" in text
            ):
                ground_id = policy.policy_id
                break

    return {
        ShippingPreset.STANDARD_ENVELOPE.value: standard_id,
        ShippingPreset.GROUND_ADVANTAGE.value: ground_id,
        ShippingPreset.GROUND_ADVANTAGE_INSURED.value: insured_id,
    }


def _find_aspect_values(
    aspects: dict[str, list[str]], aspect_name: str
) -> list[str]:
    if aspect_name in aspects:
        return [str(v).strip() for v in aspects[aspect_name] if str(v).strip()]
    target = aspect_name.lower()
    for key, values in aspects.items():
        if key.lower() == target:
            return [str(v).strip() for v in values if str(v).strip()]
    return []


def _format_condition_descriptors(
    descriptors: list[ConditionDescriptorInput] | list[dict[str, Any]],
) -> list[dict[str, Any]]:
    formatted: list[dict[str, Any]] = []
    for desc in descriptors:
        if isinstance(desc, ConditionDescriptorInput):
            entry: dict[str, Any] = {
                "name": desc.name,
                "values": list(desc.values),
            }
            if desc.additional_info is not None:
                entry["additionalInfo"] = desc.additional_info
        else:
            entry = {
                "name": str(desc["name"]),
                "values": [str(v) for v in desc.get("values", [])],
            }
            if desc.get("additional_info") is not None:
                entry["additionalInfo"] = desc["additional_info"]
            elif desc.get("additionalInfo") is not None:
                entry["additionalInfo"] = desc["additionalInfo"]
        formatted.append(entry)
    return formatted


class ListingService:
    """High-level eBay account check, policy resolution, draft, and publish service."""

    def __init__(
        self,
        settings: Settings,
        client: EbayClient,
        requirements_service: ListingRequirementsService | None = None,
    ) -> None:
        self.settings = settings
        self.client = client
        self.requirements_service = requirements_service or ListingRequirementsService(
            settings, client
        )

    async def setup_check(self, storage: Any = None) -> SetupCheckResult:
        """Verify eBay token, business policies opt-in, policies, location, and storage."""
        issues: list[str] = []
        details: dict[str, Any] = {}

        token_valid = False
        business_policies_opted_in = False
        fulfillment_count = 0
        payment_count = 0
        return_count = 0
        inventory_location_exists = False

        try:
            await self.client.token_manager.get_user_access_token()
            token_valid = True
        except Exception as exc:
            issues.append(f"eBay user token check failed: {exc}")

        if token_valid:
            try:
                programs = await self.client.get_opted_in_programs()
                details["opted_in_programs"] = programs
                business_policies_opted_in = "SELLING_POLICY_MANAGEMENT" in programs
                if not business_policies_opted_in:
                    issues.append(
                        "Account is not opted into SELLING_POLICY_MANAGEMENT business policies."
                    )
            except Exception as exc:
                issues.append(f"Failed to check opted-in programs: {exc}")

            marketplace_id = self.settings.ebay_marketplace_id
            try:
                policies = await self.list_policies()
                fulfillment_count = len(policies.fulfillment_policies)
                payment_count = len(policies.payment_policies)
                return_count = len(policies.return_policies)
                details["resolved_presets"] = policies.resolved_presets

                if fulfillment_count == 0:
                    issues.append(f"No fulfillment policies found for {marketplace_id}.")
                if payment_count == 0:
                    issues.append(f"No payment policies found for {marketplace_id}.")
                if return_count == 0:
                    issues.append(f"No return policies found for {marketplace_id}.")
            except Exception as exc:
                issues.append(f"Failed to fetch business policies: {exc}")

            try:
                location = await self.client.get_inventory_location(
                    self.settings.ebay_merchant_location_key
                )
                inventory_location_exists = location is not None
                if not inventory_location_exists:
                    issues.append(
                        "Inventory location "
                        f"'{self.settings.ebay_merchant_location_key}' does not exist."
                    )
            except Exception as exc:
                issues.append(f"Failed to check inventory location: {exc}")

        storage_backend, storage_ok = await _storage_health_check(storage)
        if not storage_backend:
            storage_backend = self.settings.storage_backend
        if not storage_ok:
            issues.append(f"Storage backend '{storage_backend}' is unavailable or unhealthy.")

        ok = (
            token_valid
            and business_policies_opted_in
            and fulfillment_count > 0
            and payment_count > 0
            and return_count > 0
            and inventory_location_exists
            and storage_ok
        )

        return SetupCheckResult(
            ok=ok,
            ebay_env=self.settings.ebay_env,
            marketplace_id=self.settings.ebay_marketplace_id,
            token_valid=token_valid,
            business_policies_opted_in=business_policies_opted_in,
            fulfillment_policies_count=fulfillment_count,
            payment_policies_count=payment_count,
            return_policies_count=return_count,
            inventory_location_exists=inventory_location_exists,
            merchant_location_key=self.settings.ebay_merchant_location_key,
            storage_backend=storage_backend,
            storage_ok=storage_ok,
            issues=issues,
            details=details,
        )

    async def list_policies(self) -> PoliciesResult:
        """Fetch Account API policies and resolve shipping/payment/return preset IDs."""
        mp = self.settings.ebay_marketplace_id
        raw_fulfillment = await self.client.get_fulfillment_policies(mp)
        raw_payment = await self.client.get_payment_policies(mp)
        raw_return = await self.client.get_return_policies(mp)

        fulfillment_policies = [
            PolicySummary(
                policy_id=str(p.get("fulfillmentPolicyId", "")),
                name=str(p.get("name", "")),
                policy_type="fulfillment",
                description=p.get("description"),
                shipping_services=_extract_shipping_services(p),
            )
            for p in raw_fulfillment
            if isinstance(p, dict)
        ]
        payment_policies = [
            PolicySummary(
                policy_id=str(p.get("paymentPolicyId", "")),
                name=str(p.get("name", "")),
                policy_type="payment",
                description=p.get("description"),
            )
            for p in raw_payment
            if isinstance(p, dict)
        ]
        return_policies = [
            PolicySummary(
                policy_id=str(p.get("returnPolicyId", "")),
                name=str(p.get("name", "")),
                policy_type="return",
                description=p.get("description"),
            )
            for p in raw_return
            if isinstance(p, dict)
        ]

        resolved_presets = _resolve_fulfillment_presets(fulfillment_policies, self.settings)
        resolved_presets["payment"] = (
            self.settings.ebay_payment_policy_id
            or (payment_policies[0].policy_id if payment_policies else None)
        )
        resolved_presets["return"] = (
            self.settings.ebay_return_policy_id
            or (return_policies[0].policy_id if return_policies else None)
        )

        return PoliciesResult(
            marketplace_id=mp,
            fulfillment_policies=fulfillment_policies,
            payment_policies=payment_policies,
            return_policies=return_policies,
            resolved_presets=resolved_presets,
        )

    async def create_draft(self, card: CardDraftInput, storage: Any) -> DraftResult:
        """Create or idempotently update an inventory item and unpublished offer."""
        if len(card.title) > _MAX_TITLE_LENGTH:
            raise ValueError(
                f"Title exceeds eBay {_MAX_TITLE_LENGTH}-character limit ({len(card.title)} chars)."
            )

        manifest = await _storage_load_manifest(storage, card.batch_id)
        manifest_card: ManifestCard | None = (
            manifest.get_card(card.card_id) if manifest is not None else None
        )

        sku = card.sku or generate_sku(
            card.domain,
            card.set_code,
            card.card_number,
            seq=card.seq,
            year=card.year,
        )

        if manifest is not None:
            existing_with_sku = manifest.get_card_by_sku(sku)
            if existing_with_sku is not None and existing_with_sku.card_id != card.card_id:
                raise ValueError(
                    f"SKU '{sku}' is already assigned to card '{existing_with_sku.card_id}'."
                )

        warnings: list[str] = []
        flags: list[str] = list(dict.fromkeys(card.flags))

        requirements = await self.requirements_service.get_listing_requirements(card.category_id)
        for req_aspect in requirements.required_aspects:
            values = _find_aspect_values(card.aspects, req_aspect.name)
            if not values:
                warnings.append(f"Missing required aspect: {req_aspect.name}")
                if "missing_required_aspects" not in flags:
                    flags.append("missing_required_aspects")

        if card.price >= self.settings.high_value_review_threshold:
            if "high_value_review" not in flags:
                flags.append("high_value_review")

        image_paths = list(card.image_paths)
        if not image_paths and manifest_card is not None:
            image_paths = [
                path
                for path in (manifest_card.cropped_front, manifest_card.cropped_back)
                if path
            ]

        if not image_paths:
            warnings.append("No cropped images provided for upload.")

        shipping_preset = select_shipping_preset(card.price, card.is_graded, self.settings)

        try:
            image_urls: list[str] = []
            for img_path in image_paths:
                img_bytes = await _storage_read_bytes(storage, img_path)
                filename = Path(img_path).name or "card.jpg"
                uploaded_url = await self.client.create_image_from_file(
                    img_bytes, filename=filename
                )
                image_urls.append(uploaded_url)

            product_payload: dict[str, Any] = {
                "title": card.title,
                "description": card.description,
                "aspects": card.aspects,
            }
            if image_urls:
                product_payload["imageUrls"] = image_urls

            inventory_payload: dict[str, Any] = {
                "product": product_payload,
                "condition": card.condition_enum,
                "availability": {
                    "shipToLocationAvailability": {
                        "quantity": card.quantity,
                    }
                },
            }
            if card.condition_descriptors:
                inventory_payload["conditionDescriptors"] = _format_condition_descriptors(
                    card.condition_descriptors
                )

            await self.client.create_or_replace_inventory_item(sku, inventory_payload)

            policies = await self.list_policies()
            fulfillment_policy_id = (
                card.fulfillment_policy_id
                or policies.resolved_presets.get(shipping_preset.value)
            )
            if not fulfillment_policy_id:
                raise ValueError(
                    "Could not resolve fulfillment policy ID for shipping preset "
                    f"'{shipping_preset.value}'."
                )

            payment_policy_id = (
                card.payment_policy_id or policies.resolved_presets.get("payment")
            )
            return_policy_id = (
                card.return_policy_id or policies.resolved_presets.get("return")
            )

            listing_policies: dict[str, Any] = {
                "fulfillmentPolicyId": fulfillment_policy_id,
            }
            if payment_policy_id:
                listing_policies["paymentPolicyId"] = payment_policy_id
            if return_policy_id:
                listing_policies["returnPolicyId"] = return_policy_id

            merchant_location_key = (
                card.merchant_location_key or self.settings.ebay_merchant_location_key
            )
            offer_payload: dict[str, Any] = {
                "sku": sku,
                "marketplaceId": self.settings.ebay_marketplace_id,
                "format": "FIXED_PRICE",
                "availableQuantity": card.quantity,
                "categoryId": card.category_id,
                "listingDescription": card.description,
                "listingPolicies": listing_policies,
                "merchantLocationKey": merchant_location_key,
                "pricingSummary": {
                    "price": {
                        "value": f"{card.price:.2f}",
                        "currency": "USD",
                    }
                },
            }

            existing_offers = await self.client.get_offers_by_sku(sku)
            unpublished_offer = next(
                (
                    offer
                    for offer in existing_offers
                    if offer.get("status") != "PUBLISHED"
                    and not (offer.get("listing") or {}).get("listingId")
                ),
                None,
            )

            if unpublished_offer is not None and unpublished_offer.get("offerId"):
                offer_id = str(unpublished_offer["offerId"])
                await self.client.update_offer(offer_id, offer_payload)
            else:
                offer_id = await self.client.create_offer(offer_payload)

        except EbayAPIError as exc:
            if manifest is not None and manifest_card is not None:
                manifest_card.status = CardStatus.FAILED
                manifest_card.sku = sku
                manifest_card.error = str(exc)
                await _storage_save_manifest(storage, manifest)
            raise

        if manifest is not None and manifest_card is not None:
            manifest_card.status = CardStatus.DRAFTED
            manifest_card.sku = sku
            manifest_card.offer_id = offer_id
            manifest_card.title = card.title
            manifest_card.category_id = card.category_id
            manifest_card.price = card.price
            manifest_card.shipping_preset = shipping_preset
            manifest_card.flags = flags
            manifest_card.error = None
            await _storage_save_manifest(storage, manifest)

        return DraftResult(
            batch_id=card.batch_id,
            card_id=card.card_id,
            sku=sku,
            offer_id=offer_id,
            status=CardStatus.DRAFTED,
            shipping_preset=shipping_preset,
            fulfillment_policy_id=fulfillment_policy_id,
            image_urls=image_urls,
            flags=flags,
            warnings=warnings,
        )

    async def update_draft(
        self,
        sku: str,
        changes: dict[str, Any],
        storage: Any = None,
        batch_id: str | None = None,
    ) -> dict[str, Any]:
        """Update an existing unpublished offer and, if product fields changed, inventory item."""
        if "title" in changes and len(str(changes["title"])) > _MAX_TITLE_LENGTH:
            raise ValueError(
                f"Title exceeds eBay {_MAX_TITLE_LENGTH}-character limit."
            )

        offers = await self.client.get_offers_by_sku(sku)
        if not offers:
            raise ValueError(f"No offers found for SKU '{sku}'.")

        target_offer = next(
            (
                offer
                for offer in offers
                if offer.get("status") != "PUBLISHED"
                and not (offer.get("listing") or {}).get("listingId")
            ),
            offers[0],
        )
        offer_id = str(target_offer["offerId"])

        manifest = (
            await _storage_load_manifest(storage, batch_id)
            if batch_id and storage is not None
            else None
        )
        manifest_card = manifest.get_card_by_sku(sku) if manifest is not None else None

        offer_payload: dict[str, Any] = {
            key: value
            for key, value in target_offer.items()
            if key not in {"offerId", "status", "listing"}
        }
        offer_payload.setdefault("sku", sku)
        offer_payload.setdefault("marketplaceId", self.settings.ebay_marketplace_id)
        offer_payload.setdefault("format", "FIXED_PRICE")

        new_price: float | None = None
        if "price" in changes:
            new_price = float(changes["price"])
            offer_payload["pricingSummary"] = {
                "price": {
                    "value": f"{new_price:.2f}",
                    "currency": "USD",
                }
            }
        else:
            existing_price = (
                (offer_payload.get("pricingSummary") or {}).get("price") or {}
            ).get("value")
            if existing_price is not None:
                new_price = float(existing_price)

        if "category_id" in changes:
            offer_payload["categoryId"] = str(changes["category_id"])
        if "description" in changes:
            offer_payload["listingDescription"] = str(changes["description"])
        if "quantity" in changes:
            offer_payload["availableQuantity"] = int(changes["quantity"])

        listing_policies = dict(offer_payload.get("listingPolicies") or {})
        new_preset: ShippingPreset | None = None
        if (
            ("price" in changes or "is_graded" in changes)
            and "fulfillment_policy_id" not in changes
            and new_price is not None
        ):
            is_graded = bool(
                changes.get(
                    "is_graded",
                    manifest_card.is_slab if manifest_card is not None else False,
                )
            )
            new_preset = select_shipping_preset(new_price, is_graded, self.settings)
            policies = await self.list_policies()
            resolved_fp = policies.resolved_presets.get(new_preset.value)
            if resolved_fp:
                listing_policies["fulfillmentPolicyId"] = resolved_fp

        if "fulfillment_policy_id" in changes:
            listing_policies["fulfillmentPolicyId"] = changes["fulfillment_policy_id"]
        if "payment_policy_id" in changes:
            listing_policies["paymentPolicyId"] = changes["payment_policy_id"]
        if "return_policy_id" in changes:
            listing_policies["returnPolicyId"] = changes["return_policy_id"]

        if listing_policies:
            offer_payload["listingPolicies"] = listing_policies

        await self.client.update_offer(offer_id, offer_payload)

        if any(field in changes for field in _INVENTORY_UPDATE_FIELDS):
            product_payload: dict[str, Any] = {}
            title = changes.get("title") or (
                manifest_card.title if manifest_card is not None else None
            )
            if title is not None:
                product_payload["title"] = str(title)

            description = changes.get("description") or offer_payload.get(
                "listingDescription"
            )
            if description is not None:
                product_payload["description"] = str(description)

            if "aspects" in changes:
                product_payload["aspects"] = changes["aspects"]
            if "image_urls" in changes:
                product_payload["imageUrls"] = changes["image_urls"]

            quantity = int(
                changes.get(
                    "quantity",
                    offer_payload.get("availableQuantity", 1),
                )
            )
            inventory_payload: dict[str, Any] = {
                "product": product_payload,
                "availability": {
                    "shipToLocationAvailability": {
                        "quantity": quantity,
                    }
                },
            }
            if "condition_enum" in changes:
                inventory_payload["condition"] = changes["condition_enum"]
            if "condition_descriptors" in changes:
                inventory_payload["conditionDescriptors"] = _format_condition_descriptors(
                    changes["condition_descriptors"]
                )

            await self.client.create_or_replace_inventory_item(sku, inventory_payload)

        if manifest is not None and manifest_card is not None:
            if "title" in changes:
                manifest_card.title = str(changes["title"])
            if "category_id" in changes:
                manifest_card.category_id = str(changes["category_id"])
            if "price" in changes and new_price is not None:
                manifest_card.price = new_price
                if (
                    new_price >= self.settings.high_value_review_threshold
                    and "high_value_review" not in manifest_card.flags
                ):
                    manifest_card.flags.append("high_value_review")
                elif (
                    new_price < self.settings.high_value_review_threshold
                    and "high_value_review" in manifest_card.flags
                ):
                    manifest_card.flags = [
                        f for f in manifest_card.flags if f != "high_value_review"
                    ]
            if new_preset is not None:
                manifest_card.shipping_preset = new_preset
            await _storage_save_manifest(storage, manifest)

        return {
            "sku": sku,
            "offer_id": offer_id,
            "updated_fields": sorted(changes.keys()),
            "shipping_preset": new_preset.value if new_preset else None,
        }

    async def publish(
        self,
        offer_ids: list[str],
        confirm: bool,
        storage: Any,
        batch_id: str | None = None,
    ) -> PublishResult:
        """Publish approved offers, continuing past individual eBay API failures."""
        if not confirm:
            raise ValueError("Explicit confirm=True is required to publish offers.")

        manifest = (
            await _storage_load_manifest(storage, batch_id)
            if batch_id and storage is not None
            else None
        )

        results: list[PublishCardResult] = []
        published_count = 0
        failed_count = 0

        for offer_id in offer_ids:
            manifest_card = (
                manifest.get_card_by_offer_id(offer_id) if manifest is not None else None
            )
            sku = manifest_card.sku if manifest_card is not None else None
            card_id = manifest_card.card_id if manifest_card is not None else None

            try:
                listing_id = await self.client.publish_offer(offer_id)
                published_count += 1
                results.append(
                    PublishCardResult(
                        offer_id=offer_id,
                        sku=sku,
                        card_id=card_id,
                        published=True,
                        listing_id=listing_id,
                    )
                )
                if manifest_card is not None:
                    manifest_card.status = CardStatus.PUBLISHED
                    manifest_card.listing_id = listing_id
                    manifest_card.error = None
            except EbayAPIError as exc:
                failed_count += 1
                results.append(
                    PublishCardResult(
                        offer_id=offer_id,
                        sku=sku,
                        card_id=card_id,
                        published=False,
                        error=str(exc),
                    )
                )
                if manifest_card is not None:
                    manifest_card.status = CardStatus.FAILED
                    manifest_card.error = str(exc)

        if manifest is not None:
            await _storage_save_manifest(storage, manifest)

        return PublishResult(
            published_count=published_count,
            failed_count=failed_count,
            results=results,
        )
