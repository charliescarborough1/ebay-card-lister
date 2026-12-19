"""MCP tool definitions wiring all 12 eBay Card Lister tools to backend services."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from typing import Any

from fastmcp import FastMCP
from fastmcp.utilities.types import Image

from ebay_lister.config import Settings
from ebay_lister.ebay import (
    EbayClient,
    EbayTokenManager,
    ListingRequirementsService,
    ListingService,
)
from ebay_lister.imaging import prep_batch_images
from ebay_lister.models import CardDraftInput
from ebay_lister.pricing import CompsService, TcgcsvClient
from ebay_lister.storage import DriveInboxPuller, StorageBackend, create_storage_backend


@dataclass
class AppContainer:
    """Dependency container holding all initialized services for the MCP server."""

    settings: Settings
    storage: StorageBackend
    drive_puller: DriveInboxPuller
    ebay_client: EbayClient
    requirements_service: ListingRequirementsService
    listing_service: ListingService
    tcgcsv_client: TcgcsvClient
    comps_service: CompsService

    async def aclose(self) -> None:
        if hasattr(self.ebay_client, "aclose"):
            await self.ebay_client.aclose()
        if hasattr(self.tcgcsv_client, "aclose"):
            await self.tcgcsv_client.aclose()
        elif hasattr(self.tcgcsv_client, "close"):
            await self.tcgcsv_client.close()


def create_container(
    settings: Settings,
    *,
    storage: StorageBackend | None = None,
    drive_puller: DriveInboxPuller | None = None,
    ebay_client: EbayClient | None = None,
    tcgcsv_client: TcgcsvClient | None = None,
) -> AppContainer:
    """Create an AppContainer with real or injected services."""
    storage_backend = storage or create_storage_backend(settings)
    drive = drive_puller or DriveInboxPuller(settings=settings, storage=storage_backend)
    token_manager = EbayTokenManager(settings=settings)
    ebay = ebay_client or EbayClient(settings=settings, token_manager=token_manager)
    requirements = ListingRequirementsService(settings=settings, client=ebay)
    listing = ListingService(
        settings=settings,
        client=ebay,
        requirements_service=requirements,
    )
    tcgcsv = tcgcsv_client or TcgcsvClient(settings=settings)
    comps = CompsService(settings=settings, tcgcsv_client=tcgcsv, ebay_client=ebay)

    return AppContainer(
        settings=settings,
        storage=storage_backend,
        drive_puller=drive,
        ebay_client=ebay,
        requirements_service=requirements,
        listing_service=listing,
        tcgcsv_client=tcgcsv,
        comps_service=comps,
    )


def register_tools(mcp: FastMCP, container: AppContainer) -> None:
    """Register all 12 eBay Card Lister MCP tools on a FastMCP instance."""

    @mcp.tool()
    async def setup_check() -> dict[str, Any]:
        """Verify eBay OAuth token, business policy opt-in, inventory location, and storage."""
        result = await container.listing_service.setup_check(storage=container.storage)
        return result.model_dump(mode="json")

    @mcp.tool()
    def get_upload_urls(
        count: int,
        batch_id: str | None = None,
        content_type: str = "image/jpeg",
    ) -> dict[str, Any]:
        """Return short-lived signed PUT URLs for uploading raw card photos to a batch."""
        if count < 1 or count > 200:
            raise ValueError("count must be between 1 and 200.")
        result = container.storage.create_upload_slots(
            count=count,
            batch_id=batch_id,
            content_type=content_type,
            expires_minutes=container.settings.signed_url_expiry_minutes,
        )
        return result.model_dump(mode="json")

    @mcp.tool()
    def pull_drive_inbox(batch_id: str | None = None) -> dict[str, Any]:
        """Copy new photos from the shared Google Drive inbox folder into a staging batch."""
        result = container.drive_puller.pull_inbox(batch_id=batch_id)
        return result.model_dump(mode="json")

    @mcp.tool()
    def prep_images(
        batch_id: str,
        max_cards: int = 10,
        offset: int = 0,
    ) -> list[Any]:
        """Crop, straighten, pair front/back photos, and return downscaled previews (~1000px).

        Processes up to `max_cards` cards starting at `offset` (default 10) to keep context light.
        Failed crops are explicitly flagged instead of silently skipped.
        """
        prepped_infos, preview_map, manifest = prep_batch_images(
            storage=container.storage,
            batch_id=batch_id,
            max_cards=max_cards,
            offset=offset,
        )
        summary = {
            "batch_id": batch_id,
            "total_cards_in_batch": len(manifest.cards),
            "returned_cards": len(prepped_infos),
            "offset": offset,
            "unpaired_files": manifest.unpaired_files,
            "cards": [info.model_dump(mode="json") for info in prepped_infos],
        }
        response: list[Any] = [json.dumps(summary, indent=2)]
        for info in prepped_infos:
            front_key = f"{info.card_id}_front"
            back_key = f"{info.card_id}_back"
            if front_key in preview_map:
                response.append(f"Image: {info.card_id} FRONT (slab={info.is_slab})")
                response.append(Image(data=preview_map[front_key], format="jpeg"))
            if back_key in preview_map:
                response.append(f"Image: {info.card_id} BACK (slab={info.is_slab})")
                response.append(Image(data=preview_map[back_key], format="jpeg"))
        return response

    @mcp.tool()
    async def suggest_category(text: str) -> list[dict[str, Any]]:
        """Return eBay leaf category suggestions for a card description or title."""
        suggestions = await container.requirements_service.suggest_category(text)
        return [s.model_dump(mode="json") for s in suggestions]

    @mcp.tool()
    async def get_listing_requirements(
        category_id: str,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Return cached required/recommended item specifics and condition descriptor IDs."""
        reqs = await container.requirements_service.get_listing_requirements(
            category_id=category_id,
            force_refresh=force_refresh,
        )
        return reqs.model_dump(mode="json")

    @mcp.tool()
    async def find_comps(
        query: str,
        category_id: str,
        set_hint: str | None = None,
        card_number: str | None = None,
        finish_hint: str | None = None,
    ) -> dict[str, Any]:
        """Return price evidence (TCGCSV for Pokémon + active eBay comps) and confidence flags."""
        result = await container.comps_service.find_comps(
            query=query,
            category_id=category_id,
            set_hint=set_hint,
            card_number=card_number,
            finish_hint=finish_hint,
        )
        return result.model_dump(mode="json")

    @mcp.tool()
    async def list_policies() -> dict[str, Any]:
        """List eBay shipping, return, and payment policies plus resolved shipping presets."""
        result = await container.listing_service.list_policies()
        return result.model_dump(mode="json")

    @mcp.tool()
    async def create_draft(card: CardDraftInput) -> dict[str, Any]:
        """Upload cropped images to eBay, create inventory item, and create an unpublished offer."""
        result = await container.listing_service.create_draft(
            card=card,
            storage=container.storage,
        )
        return result.model_dump(mode="json")

    @mcp.tool()
    async def update_draft(
        sku: str,
        changes: dict[str, Any],
        batch_id: str | None = None,
    ) -> dict[str, Any]:
        """Edit an existing unpublished draft offer or inventory item by SKU."""
        return await container.listing_service.update_draft(
            sku=sku,
            changes=changes,
            storage=container.storage,
            batch_id=batch_id,
        )

    @mcp.tool()
    async def publish(
        offer_ids: list[str],
        confirm: bool = False,
        batch_id: str | None = None,
    ) -> dict[str, Any]:
        """Publish explicitly approved draft offers on eBay. Requires confirm=True."""
        result = await container.listing_service.publish(
            offer_ids=offer_ids,
            confirm=confirm,
            storage=container.storage,
            batch_id=batch_id,
        )
        return result.model_dump(mode="json")

    @mcp.tool()
    def batch_status(batch_id: str) -> dict[str, Any]:
        """Read batches/<batch_id>/manifest.json and summarize staged/drafted/published/failed."""
        manifest = container.storage.load_manifest(batch_id)
        if manifest is None:
            raise ValueError(f"Batch '{batch_id}' not found.")

        counts = Counter(card.status.value for card in manifest.cards)
        return {
            "batch_id": manifest.batch_id,
            "source": manifest.source,
            "created_at": manifest.created_at,
            "updated_at": manifest.updated_at,
            "total_cards": len(manifest.cards),
            "counts": dict(counts),
            "unpaired_files": manifest.unpaired_files,
            "cards": [card.model_dump(mode="json") for card in manifest.cards],
        }
