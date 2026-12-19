"""Cached eBay category suggestion, item aspect, and condition policy lookups."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any

from ebay_lister.config import Settings
from ebay_lister.ebay.client import EbayClient
from ebay_lister.models import (
    AspectRequirement,
    CategorySuggestion,
    ConditionDescriptor,
    ConditionDescriptorValue,
    ConditionPolicyOption,
    ListingRequirements,
)

logger = logging.getLogger(__name__)

_DEFAULT_TTL_SECONDS = 24 * 60 * 60

# Fallback mapping from eBay numeric conditionId to Inventory API ConditionEnum
# when Metadata API responses omit an explicit conditionEnum field.
_CONDITION_ID_TO_ENUM: dict[str, str] = {
    "1000": "NEW",
    "1500": "NEW_OTHER",
    "1750": "NEW_WITH_DEFECTS",
    "2000": "CERTIFIED_REFURBISHED",
    "2500": "SELLER_REFURBISHED",
    "2750": "LIKE_NEW",
    "3000": "USED_EXCELLENT",
    "4000": "USED_VERY_GOOD",
    "5000": "USED_GOOD",
    "6000": "USED_ACCEPTABLE",
    "7000": "FOR_PARTS_OR_NOT_WORKING",
}


def _parse_aspects(
    raw_aspects: list[dict[str, Any]],
) -> tuple[list[AspectRequirement], list[AspectRequirement]]:
    required_aspects: list[AspectRequirement] = []
    recommended_aspects: list[AspectRequirement] = []

    for item in raw_aspects:
        if not isinstance(item, dict):
            continue
        name = str(item.get("localizedAspectName") or item.get("name") or "").strip()
        if not name:
            continue

        constraint = item.get("aspectConstraint") or {}
        is_required = bool(constraint.get("aspectRequired", False))
        usage = str(constraint.get("aspectUsage") or "").upper()
        is_recommended = not is_required and usage == "RECOMMENDED"

        if not is_required and not is_recommended:
            continue

        mode = str(constraint.get("aspectMode") or "FREE_TEXT")
        cardinality = str(constraint.get("itemToAspectCardinality") or "SINGLE")

        allowed_values = [
            str(val["localizedValue"])
            for val in item.get("aspectValues", [])
            if isinstance(val, dict) and val.get("localizedValue") is not None
        ]

        aspect = AspectRequirement(
            name=name,
            required=is_required,
            recommended=is_recommended,
            mode=mode,
            cardinality=cardinality,
            allowed_values=allowed_values,
        )
        if is_required:
            required_aspects.append(aspect)
        else:
            recommended_aspects.append(aspect)

    return required_aspects, recommended_aspects


def _parse_condition_descriptors(
    raw_descriptors: list[dict[str, Any]],
) -> list[ConditionDescriptor]:
    descriptors: list[ConditionDescriptor] = []
    for raw in raw_descriptors:
        if not isinstance(raw, dict):
            continue
        descriptor_id = str(
            raw.get("conditionDescriptorId")
            or raw.get("descriptorId")
            or raw.get("id")
            or ""
        ).strip()
        name = str(
            raw.get("conditionDescriptorName")
            or raw.get("name")
            or ""
        ).strip()
        if not descriptor_id and not name:
            continue

        constraint = raw.get("conditionDescriptorConstraint") or {}
        usage = str(constraint.get("usage") or "").upper()
        required = bool(raw.get("required", False)) or usage == "REQUIRED"
        mode = str(constraint.get("mode") or raw.get("mode") or "SELECTION_ONLY")

        raw_values = raw.get("conditionDescriptorValues") or raw.get("values") or []
        values: list[ConditionDescriptorValue] = []
        for val in raw_values:
            if not isinstance(val, dict):
                continue
            value_id = str(
                val.get("conditionDescriptorValueId")
                or val.get("valueId")
                or val.get("id")
                or ""
            ).strip()
            meaning = str(
                val.get("conditionDescriptorValueName")
                or val.get("meaning")
                or val.get("name")
                or ""
            ).strip()
            if value_id or meaning:
                values.append(ConditionDescriptorValue(value_id=value_id, meaning=meaning))

        descriptors.append(
            ConditionDescriptor(
                descriptor_id=descriptor_id,
                name=name,
                required=required,
                mode=mode,
                values=values,
            )
        )
    return descriptors


def _parse_condition_policies(
    raw_policies: dict[str, Any],
    category_id: str,
) -> list[ConditionPolicyOption]:
    policy_blocks = raw_policies.get("itemConditionPolicies")
    item_conditions: list[dict[str, Any]] = []

    if isinstance(policy_blocks, list):
        matching_block: dict[str, Any] | None = None
        for block in policy_blocks:
            if isinstance(block, dict) and str(block.get("categoryId", "")) == str(category_id):
                matching_block = block
                break
        if matching_block is None and policy_blocks and isinstance(policy_blocks[0], dict):
            matching_block = policy_blocks[0]
        if matching_block is not None:
            item_conditions = list(matching_block.get("itemConditions", []))
    elif isinstance(raw_policies.get("itemConditions"), list):
        item_conditions = list(raw_policies.get("itemConditions", []))

    options: list[ConditionPolicyOption] = []
    for cond in item_conditions:
        if not isinstance(cond, dict):
            continue
        condition_id = str(cond.get("conditionId") or "").strip()
        description = str(
            cond.get("conditionDescription") or cond.get("description") or ""
        ).strip()
        condition_enum = str(
            cond.get("conditionEnum")
            or _CONDITION_ID_TO_ENUM.get(condition_id, "")
        ).strip()
        descriptors = _parse_condition_descriptors(
            list(cond.get("conditionDescriptors", []))
        )
        options.append(
            ConditionPolicyOption(
                condition_id=condition_id,
                condition_enum=condition_enum,
                description=description,
                descriptors=descriptors,
            )
        )
    return options


class ListingRequirementsService:
    """Provides category suggestions and 24h-cached aspect & condition requirements."""

    def __init__(
        self,
        settings: Settings,
        client: EbayClient,
        ttl_seconds: int = _DEFAULT_TTL_SECONDS,
    ) -> None:
        self.settings = settings
        self.client = client
        self.ttl_seconds = ttl_seconds
        self._memory_cache: dict[tuple[str, str], tuple[float, ListingRequirements]] = {}

    def _cache_file_path(self, marketplace_id: str, category_id: str) -> Path:
        safe_mp = marketplace_id.replace("/", "_")
        safe_cat = category_id.replace("/", "_")
        return self.settings.cache_dir / f"requirements_{safe_mp}_{safe_cat}.json"

    def _load_disk_cache(
        self, marketplace_id: str, category_id: str
    ) -> ListingRequirements | None:
        path = self._cache_file_path(marketplace_id, category_id)
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            cached_at = float(payload.get("cached_at", 0.0))
            if (time.time() - cached_at) >= self.ttl_seconds:
                return None
            req_data = payload.get("requirements")
            if not isinstance(req_data, dict):
                return None
            req = ListingRequirements.model_validate(req_data)
            return req.model_copy(update={"cached": True})
        except Exception as exc:
            logger.warning("Failed to read requirements cache %s: %s", path, exc)
            return None

    def _save_disk_cache(
        self, marketplace_id: str, category_id: str, req: ListingRequirements
    ) -> None:
        path = self._cache_file_path(marketplace_id, category_id)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "cached_at": time.time(),
                "requirements": req.model_copy(update={"cached": False}).model_dump(),
            }
            path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        except Exception as exc:
            logger.warning("Failed to write requirements cache %s: %s", path, exc)

    async def suggest_category(self, text: str) -> list[CategorySuggestion]:
        """Suggest eBay leaf categories matching the given text."""
        marketplace_id = self.settings.ebay_marketplace_id
        raw_suggestions = await self.client.get_category_suggestions(text, marketplace_id)
        suggestions: list[CategorySuggestion] = []
        for item in raw_suggestions:
            if not isinstance(item, dict):
                continue
            category = item.get("category") or {}
            cat_id = str(category.get("categoryId") or "").strip()
            cat_name = str(category.get("categoryName") or "").strip()
            if not cat_id:
                continue
            ancestors = [
                str(anc["categoryName"])
                for anc in item.get("categoryTreeNodeAncestors", [])
                if isinstance(anc, dict) and anc.get("categoryName")
            ]
            level = item.get("categoryTreeNodeLevel")
            suggestions.append(
                CategorySuggestion(
                    category_id=cat_id,
                    category_name=cat_name,
                    category_tree_node_level=int(level) if level is not None else None,
                    ancestors=ancestors,
                )
            )
        return suggestions

    async def get_listing_requirements(
        self, category_id: str, force_refresh: bool = False
    ) -> ListingRequirements:
        """Fetch and cache required/recommended aspects and condition policies."""
        marketplace_id = self.settings.ebay_marketplace_id
        cache_key = (marketplace_id, category_id)

        if not force_refresh:
            mem_entry = self._memory_cache.get(cache_key)
            if mem_entry is not None:
                cached_at, req = mem_entry
                if (time.time() - cached_at) < self.ttl_seconds:
                    return req.model_copy(update={"cached": True})

            disk_req = self._load_disk_cache(marketplace_id, category_id)
            if disk_req is not None:
                self._memory_cache[cache_key] = (time.time(), disk_req)
                return disk_req

        raw_aspects, raw_conditions = await asyncio.gather(
            self.client.get_item_aspects_for_category(category_id, marketplace_id),
            self.client.get_item_condition_policies(category_id, marketplace_id),
        )

        required_aspects, recommended_aspects = _parse_aspects(raw_aspects)
        conditions = _parse_condition_policies(raw_conditions, category_id)

        requirements = ListingRequirements(
            category_id=category_id,
            marketplace_id=marketplace_id,
            required_aspects=required_aspects,
            recommended_aspects=recommended_aspects,
            conditions=conditions,
            cached=False,
        )

        self._memory_cache[cache_key] = (time.time(), requirements)
        self._save_disk_cache(marketplace_id, category_id, requirements)
        return requirements
