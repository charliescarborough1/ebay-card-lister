#!/usr/bin/env python3
"""Phase 2 sandbox smoke test: verify setup_check, create a test draft, and publish in sandbox.

Usage:
    EBAY_ENV=sandbox EBAY_CLIENT_ID=... EBAY_CLIENT_SECRET=... EBAY_REFRESH_TOKEN=... \
        uv run python scripts/sandbox_smoke_test.py
"""

from __future__ import annotations

import asyncio
import json

from ebay_lister.config import POKEMON_CATEGORY_ID, Settings
from ebay_lister.models import CardDomain, CardDraftInput, ConditionDescriptorInput
from ebay_lister.tools import create_container


async def run() -> None:
    settings = Settings()
    if settings.ebay_env != "sandbox":
        raise SystemExit("Refusing to run smoke test outside EBAY_ENV=sandbox!")

    container = create_container(settings)
    try:
        print("1. Running setup_check()...")
        check = await container.listing_service.setup_check(storage=container.storage)
        print(json.dumps(check.model_dump(mode="json"), indent=2))
        if not check.ok:
            raise SystemExit(f"setup_check failed: {check.issues}")

        print("\n2. Fetching listing requirements for Pokémon (183454)...")
        reqs = await container.requirements_service.get_listing_requirements(POKEMON_CATEGORY_ID)
        print(
            f"   Found {len(reqs.required_aspects)} required aspects, "
            f"{len(reqs.conditions)} condition policies"
        )

        # Pick first condition & descriptor dynamically from Metadata API
        condition_enum = reqs.conditions[0].condition_enum if reqs.conditions else "LIKE_NEW"
        descriptors: list[ConditionDescriptorInput] = []
        if reqs.conditions and reqs.conditions[0].descriptors:
            d0 = reqs.conditions[0].descriptors[0]
            if d0.values:
                descriptors.append(
                    ConditionDescriptorInput(name=d0.descriptor_id, values=[d0.values[0].value_id])
                )

        print("\n3. Creating sandbox inventory item + offer...")
        card = CardDraftInput(
            batch_id="sandbox-smoke",
            card_id="smoke_001",
            domain=CardDomain.POKEMON,
            sku="PKM-SMOKE-001-001",
            title="Pokemon Scarlet Violet Pikachu 025/198 Sandbox Smoke Test",
            description="Sandbox smoke test listing. Near Mint condition. See photos.",
            category_id=POKEMON_CATEGORY_ID,
            price=9.99,
            is_graded=False,
            condition_enum=condition_enum,
            condition_descriptors=descriptors,
            aspects={
                "Game": ["Pokémon TCG"],
                "Card Name": ["Pikachu"],
                "Set": ["Scarlet & Violet"],
                "Card Number": ["025/198"],
            },
        )
        draft = await container.listing_service.create_draft(card=card, storage=container.storage)
        print(json.dumps(draft.model_dump(mode="json"), indent=2))

        print("\n4. Publishing sandbox offer...")
        pub = await container.listing_service.publish(
            offer_ids=[draft.offer_id],
            confirm=True,
            storage=container.storage,
            batch_id="sandbox-smoke",
        )
        print(json.dumps(pub.model_dump(mode="json"), indent=2))
    finally:
        await container.aclose()


if __name__ == "__main__":
    asyncio.run(run())
