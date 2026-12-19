"""Pricing and comparable listings service (TCGCSV + eBay Browse API)."""

from __future__ import annotations

import logging
import statistics
from typing import Any, Protocol

from ebay_lister.config import POKEMON_CATEGORY_ID, Settings
from ebay_lister.models import CardDomain, CompConfidence, CompEntry, CompsResult
from ebay_lister.pricing.tcgcsv import TcgcsvClient

logger = logging.getLogger(__name__)

EBAY_COMPS_LIMIT = 15
PRICE_DIVERGENCE_THRESHOLD = 0.25


class EbayBrowseClientProtocol(Protocol):
    """Structural protocol for any eBay Browse API client providing active listings."""

    async def search_active_listings(
        self,
        query: str,
        category_id: str,
        limit: int = 15,
    ) -> list[Any]: ...


def _trimmed_median(prices: list[float]) -> float | None:
    """Compute median price, trimming top/bottom outliers when >= 5 comps exist."""
    valid = sorted(p for p in prices if p is not None and p > 0)
    if not valid:
        return None
    if len(valid) >= 5:
        trim = max(1, len(valid) // 10)
        trimmed = valid[trim:-trim]
        if trimmed:
            valid = trimmed
    return round(float(statistics.median(valid)), 2)


def _normalize_ebay_entry(raw: Any) -> CompEntry | None:
    """Normalize a CompEntry or raw eBay Browse dict into a CompEntry."""
    if isinstance(raw, CompEntry):
        if raw.price <= 0:
            return None
        return raw

    if not isinstance(raw, dict):
        return None

    title = str(raw.get("title") or "").strip()
    if not title:
        return None

    price_val: float | None = None
    currency = "USD"
    raw_price = raw.get("price")
    if isinstance(raw_price, dict):
        try:
            price_val = float(raw_price["value"])
        except (KeyError, TypeError, ValueError):
            price_val = None
        currency = str(raw_price.get("currency") or "USD")
    elif raw_price is not None:
        try:
            price_val = float(raw_price)
        except (TypeError, ValueError):
            price_val = None
        currency = str(raw.get("currency") or "USD")

    if price_val is None or price_val <= 0:
        return None

    shipping_cost = raw.get("shipping_cost")
    if shipping_cost is None and isinstance(raw.get("shippingOptions"), list):
        for opt in raw["shippingOptions"]:
            if isinstance(opt, dict) and isinstance(opt.get("shippingCost"), dict):
                try:
                    shipping_cost = float(opt["shippingCost"]["value"])
                    break
                except (KeyError, TypeError, ValueError):
                    continue
    elif shipping_cost is not None:
        try:
            shipping_cost = float(shipping_cost)
        except (TypeError, ValueError):
            shipping_cost = None

    condition = raw.get("condition")
    url = raw.get("url") or raw.get("itemWebUrl")

    return CompEntry(
        source=str(raw.get("source") or "ebay_browse"),
        title=title,
        price=round(price_val, 2),
        currency=currency,
        shipping_cost=round(shipping_cost, 2) if shipping_cost is not None else None,
        condition=str(condition) if condition is not None else None,
        subtype=str(raw["subtype"]) if raw.get("subtype") is not None else None,
        url=str(url) if url is not None else None,
    )


class CompsService:
    """Combines TCGCSV market prices (Pokémon) and eBay Browse active comps."""

    def __init__(
        self,
        settings: Settings,
        tcgcsv_client: TcgcsvClient,
        ebay_client: EbayBrowseClientProtocol | Any,
    ) -> None:
        self._settings = settings
        self._tcgcsv_client = tcgcsv_client
        self._ebay_client = ebay_client

    async def _fetch_ebay_comps(
        self,
        query: str,
        category_id: str,
        limit: int = EBAY_COMPS_LIMIT,
    ) -> tuple[list[CompEntry], str | None]:
        if self._ebay_client is None:
            return [], "No eBay Browse client configured."
        try:
            raw_results = await self._ebay_client.search_active_listings(
                query,
                category_id=category_id,
                limit=limit,
            )
        except Exception as exc:
            logger.warning("eBay active listings search failed for %r: %s", query, exc)
            return [], f"eBay Browse API error: {exc}"

        entries: list[CompEntry] = []
        for item in raw_results or []:
            normalized = _normalize_ebay_entry(item)
            if normalized is not None:
                entries.append(normalized)
        return entries, None

    async def find_comps(
        self,
        query: str,
        category_id: str,
        set_hint: str | None = None,
        card_number: str | None = None,
        finish_hint: str | None = None,
    ) -> CompsResult:
        """Find comparable pricing evidence and compute a guarded price recommendation."""
        domain = CardDomain.POKEMON if category_id == POKEMON_CATEGORY_ID else CardDomain.SPORTS
        flags: list[str] = []
        notes: list[str] = []

        if domain == CardDomain.POKEMON:
            tcg_comps: list[CompEntry] = []
            try:
                tcg_comps = await self._tcgcsv_client.search_pokemon_comps(
                    query=query,
                    set_hint=set_hint,
                    card_number=card_number,
                    finish_hint=finish_hint,
                )
            except Exception as exc:
                logger.warning("TCGCSV search failed for %r: %s", query, exc)
                notes.append(f"TCGCSV lookup error: {exc}")

            ebay_comps, ebay_err = await self._fetch_ebay_comps(
                query=query,
                category_id=category_id,
                limit=EBAY_COMPS_LIMIT,
            )
            if ebay_err:
                notes.append(ebay_err)

            all_comps = [*tcg_comps, *ebay_comps]
            valid_tcg_prices = [
                c.market_price if (c.market_price is not None and c.market_price > 0) else c.price
                for c in tcg_comps
                if (c.market_price is not None and c.market_price > 0) or c.price > 0
            ]
            tcg_anchor = round(valid_tcg_prices[0], 2) if valid_tcg_prices else None
            ebay_prices = [c.price for c in ebay_comps if c.price > 0]
            ebay_median = _trimmed_median(ebay_prices)

            if tcg_anchor is not None and ebay_median is not None:
                suggested_price = tcg_anchor
                divergence = abs(ebay_median - tcg_anchor) / tcg_anchor
                notes.append(
                    f"TCGCSV anchor: ${tcg_anchor:.2f}; "
                    f"eBay active trimmed median ({len(ebay_prices)} comps): ${ebay_median:.2f}."
                )
                if divergence <= PRICE_DIVERGENCE_THRESHOLD:
                    confidence = CompConfidence.HIGH
                else:
                    confidence = CompConfidence.MEDIUM
                    flags.append("price_divergence_review")
                    notes.append(
                        f"TCGCSV and eBay prices diverge by {divergence * 100:.1f}% (>25%)."
                    )
            elif tcg_anchor is not None:
                suggested_price = tcg_anchor
                confidence = CompConfidence.MEDIUM
                notes.append(
                    f"TCGCSV anchor only: ${tcg_anchor:.2f} (no eBay active comps found)."
                )
            elif ebay_median is not None:
                suggested_price = ebay_median
                if len(ebay_prices) >= 3:
                    confidence = CompConfidence.MEDIUM
                else:
                    confidence = CompConfidence.LOW
                notes.append(
                    f"No TCGCSV match; eBay active trimmed median ({len(ebay_prices)} comps): "
                    f"${ebay_median:.2f}."
                )
            else:
                suggested_price = None
                confidence = CompConfidence.LOW
                flags.append("no_comps_found")
                notes.append("No valid TCGCSV or eBay comps found; suggested price omitted.")

        else:
            # Sports: active eBay comps only; always LOW confidence + review flag.
            ebay_comps, ebay_err = await self._fetch_ebay_comps(
                query=query,
                category_id=category_id,
                limit=EBAY_COMPS_LIMIT,
            )
            if ebay_err:
                notes.append(ebay_err)

            all_comps = ebay_comps
            ebay_prices = [c.price for c in ebay_comps if c.price > 0]
            ebay_median = _trimmed_median(ebay_prices)

            confidence = CompConfidence.LOW
            flags.append("sports_active_comps_only_review")

            if ebay_median is not None:
                suggested_price = ebay_median
                notes.append(
                    f"Sports active eBay comps only ({len(ebay_prices)} comps); "
                    f"trimmed median ${ebay_median:.2f}."
                )
            else:
                suggested_price = None
                flags.append("no_comps_found")
                notes.append("No valid eBay active comps found; suggested price omitted.")

        if (
            suggested_price is not None
            and suggested_price >= self._settings.high_value_review_threshold
        ):
            flags.append("high_value_review")

        all_prices = [c.price for c in all_comps if c.price > 0]
        price_range = (
            (round(min(all_prices), 2), round(max(all_prices), 2)) if all_prices else None
        )

        return CompsResult(
            query=query,
            category_id=category_id,
            domain=domain,
            suggested_price=suggested_price,
            price_range=price_range,
            confidence=confidence,
            flags=flags,
            comps=all_comps,
            notes=notes,
        )
