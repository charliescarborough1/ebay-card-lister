"""Shared Pydantic data models for manifests, eBay payloads, comps, and MCP tool I/O."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class CardDomain(StrEnum):
    POKEMON = "pokemon"
    SPORTS = "sports"


class CardStatus(StrEnum):
    STAGED = "staged"
    PREPPED = "prepped"
    CROP_FAILED = "crop_failed"
    DRAFTED = "drafted"
    PUBLISHED = "published"
    FAILED = "failed"


class ShippingPreset(StrEnum):
    STANDARD_ENVELOPE = "standard_envelope"
    GROUND_ADVANTAGE = "ground_advantage"
    GROUND_ADVANTAGE_INSURED = "ground_advantage_insured"


class CompConfidence(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class ManifestCard(BaseModel):
    """Per-card state tracked inside batches/<batch_id>/manifest.json."""

    card_id: str
    pair_index: int = 0
    raw_front: str
    raw_back: str | None = None
    cropped_front: str | None = None
    cropped_back: str | None = None
    crop_failed: bool = False
    crop_warnings: list[str] = Field(default_factory=list)
    is_slab: bool = False
    status: CardStatus = CardStatus.STAGED
    sku: str | None = None
    offer_id: str | None = None
    listing_id: str | None = None
    title: str | None = None
    category_id: str | None = None
    price: float | None = None
    shipping_preset: ShippingPreset | None = None
    flags: list[str] = Field(default_factory=list)
    error: str | None = None


class BatchManifest(BaseModel):
    """Manifest stored at batches/<batch_id>/manifest.json."""

    batch_id: str
    source: str = "upload"
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    updated_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    cards: list[ManifestCard] = Field(default_factory=list)
    unpaired_files: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    def touch(self) -> None:
        self.updated_at = datetime.now(UTC).isoformat()

    def get_card(self, card_id: str) -> ManifestCard | None:
        for card in self.cards:
            if card.card_id == card_id:
                return card
        return None

    def get_card_by_sku(self, sku: str) -> ManifestCard | None:
        for card in self.cards:
            if card.sku == sku:
                return card
        return None

    def get_card_by_offer_id(self, offer_id: str) -> ManifestCard | None:
        for card in self.cards:
            if card.offer_id == offer_id:
                return card
        return None


class UploadSlot(BaseModel):
    index: int
    object_path: str
    upload_url: str
    content_type: str = "image/jpeg"
    expires_in_seconds: int = 900


class UploadUrlsResult(BaseModel):
    batch_id: str
    bucket: str
    slots: list[UploadSlot]


class DrivePullResult(BaseModel):
    batch_id: str
    pulled_count: int
    files: list[str] = Field(default_factory=list)
    skipped_files: list[str] = Field(default_factory=list)


class PreppedCardInfo(BaseModel):
    card_id: str
    pair_index: int
    raw_front: str
    raw_back: str | None = None
    cropped_front: str | None = None
    cropped_back: str | None = None
    crop_failed: bool = False
    is_slab: bool = False
    warnings: list[str] = Field(default_factory=list)


class CategorySuggestion(BaseModel):
    category_id: str
    category_name: str
    category_tree_node_level: int | None = None
    ancestors: list[str] = Field(default_factory=list)


class AspectRequirement(BaseModel):
    name: str
    required: bool = False
    recommended: bool = False
    mode: str = "FREE_TEXT"
    cardinality: str = "SINGLE"
    allowed_values: list[str] = Field(default_factory=list)


class ConditionDescriptorValue(BaseModel):
    value_id: str
    meaning: str


class ConditionDescriptor(BaseModel):
    descriptor_id: str
    name: str
    required: bool = False
    mode: str = "SELECTION_ONLY"
    values: list[ConditionDescriptorValue] = Field(default_factory=list)


class ConditionPolicyOption(BaseModel):
    condition_id: str
    condition_enum: str
    description: str
    descriptors: list[ConditionDescriptor] = Field(default_factory=list)


class ListingRequirements(BaseModel):
    category_id: str
    marketplace_id: str = "EBAY_US"
    required_aspects: list[AspectRequirement] = Field(default_factory=list)
    recommended_aspects: list[AspectRequirement] = Field(default_factory=list)
    conditions: list[ConditionPolicyOption] = Field(default_factory=list)
    cached: bool = False


class CompEntry(BaseModel):
    source: str  # "tcgcsv" | "ebay_browse"
    title: str
    price: float
    currency: str = "USD"
    shipping_cost: float | None = None
    condition: str | None = None
    subtype: str | None = None
    url: str | None = None
    low_price: float | None = None
    mid_price: float | None = None
    market_price: float | None = None


class CompsResult(BaseModel):
    query: str
    category_id: str
    domain: CardDomain
    suggested_price: float | None = None
    price_range: tuple[float, float] | None = None
    confidence: CompConfidence = CompConfidence.LOW
    flags: list[str] = Field(default_factory=list)
    comps: list[CompEntry] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class PolicySummary(BaseModel):
    policy_id: str
    name: str
    policy_type: str  # "fulfillment" | "payment" | "return"
    description: str | None = None
    shipping_services: list[str] = Field(default_factory=list)


class PoliciesResult(BaseModel):
    marketplace_id: str
    fulfillment_policies: list[PolicySummary] = Field(default_factory=list)
    payment_policies: list[PolicySummary] = Field(default_factory=list)
    return_policies: list[PolicySummary] = Field(default_factory=list)
    resolved_presets: dict[str, str | None] = Field(default_factory=dict)


class ConditionDescriptorInput(BaseModel):
    name: str  # Numeric descriptor ID (e.g. "40001")
    values: list[str]  # Numeric value IDs (e.g. ["400010"])
    additional_info: str | None = None


class CardDraftInput(BaseModel):
    """Input payload for create_draft(card)."""

    batch_id: str
    card_id: str
    domain: CardDomain
    title: str = Field(..., max_length=80)
    description: str
    category_id: str
    price: float = Field(..., gt=0)
    quantity: int = Field(default=1, ge=1)
    is_graded: bool = False
    condition_enum: str = "LIKE_NEW"
    condition_descriptors: list[ConditionDescriptorInput] = Field(default_factory=list)
    aspects: dict[str, list[str]] = Field(default_factory=dict)
    # SKU generation fields (optional if explicit sku is provided)
    sku: str | None = None
    set_code: str = ""
    card_number: str = ""
    year: str = ""
    seq: int = 1
    # Optional overrides
    image_paths: list[str] = Field(default_factory=list)
    fulfillment_policy_id: str | None = None
    payment_policy_id: str | None = None
    return_policy_id: str | None = None
    merchant_location_key: str | None = None
    flags: list[str] = Field(default_factory=list)


class DraftResult(BaseModel):
    batch_id: str
    card_id: str
    sku: str
    offer_id: str
    status: CardStatus = CardStatus.DRAFTED
    shipping_preset: ShippingPreset
    fulfillment_policy_id: str
    image_urls: list[str] = Field(default_factory=list)
    flags: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class PublishCardResult(BaseModel):
    offer_id: str
    sku: str | None = None
    card_id: str | None = None
    published: bool = False
    listing_id: str | None = None
    error: str | None = None


class PublishResult(BaseModel):
    published_count: int
    failed_count: int
    results: list[PublishCardResult] = Field(default_factory=list)


class SetupCheckResult(BaseModel):
    ok: bool
    ebay_env: str
    marketplace_id: str
    token_valid: bool = False
    business_policies_opted_in: bool = False
    fulfillment_policies_count: int = 0
    payment_policies_count: int = 0
    return_policies_count: int = 0
    inventory_location_exists: bool = False
    merchant_location_key: str = ""
    storage_backend: str = ""
    storage_ok: bool = False
    issues: list[str] = Field(default_factory=list)
    details: dict[str, Any] = Field(default_factory=dict)
