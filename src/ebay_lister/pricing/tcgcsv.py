"""TCGCSV Pokémon pricing client with disk caching and good-neighbor headers."""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx

from ebay_lister.config import Settings
from ebay_lister.models import CompEntry

logger = logging.getLogger(__name__)

TCGCSV_BASE_URL = "https://tcgcsv.com/tcgplayer"
TCGCSV_POKEMON_CATEGORY_ID = 3

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_CARD_NUMBER_RE = re.compile(r"\b([a-z]{0,3}\d+(?:/[a-z]{0,3}\d+)?)\b", re.IGNORECASE)
_STOPWORDS = frozenset({"the", "of", "and", "or", "in", "a", "an", "for", "pokemon", "card"})


def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower())


def _normalize_number_part(part: str) -> str:
    match = re.fullmatch(r"([a-z]*)(\d+)", part.strip().lower().lstrip("#"))
    if not match:
        return part.strip().lower().lstrip("#")
    prefix, digits = match.groups()
    return f"{prefix}{int(digits)}"


def _normalize_card_number(value: str) -> tuple[str, str]:
    """Return (full_normalized, numerator_normalized) for a card number string."""
    cleaned = value.strip().lower().lstrip("#")
    if "/" in cleaned:
        num, denom = cleaned.split("/", 1)
        norm_num = _normalize_number_part(num)
        norm_denom = _normalize_number_part(denom)
        return f"{norm_num}/{norm_denom}", norm_num
    norm = _normalize_number_part(cleaned)
    return norm, norm


def _numbers_match(a: str, b: str) -> bool:
    full_a, num_a = _normalize_card_number(a)
    full_b, num_b = _normalize_card_number(b)
    if not full_a or not full_b:
        return False
    if "/" in full_a and "/" in full_b:
        return full_a == full_b
    return num_a == num_b


def _to_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        parsed = float(val)
    except (TypeError, ValueError):
        return None
    return parsed


def _extract_product_number(product: dict[str, Any]) -> str | None:
    extended = product.get("extendedData")
    if isinstance(extended, list):
        for item in extended:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name", "")).strip().lower()
            if name in {"number", "card number", "cardnumber"}:
                val = str(item.get("value", "")).strip()
                if val:
                    return val

    name_text = str(product.get("name", ""))
    slash_match = re.search(r"\b([a-z]{0,3}\d+/[a-z]{0,3}\d+)\b", name_text, re.IGNORECASE)
    if slash_match:
        return slash_match.group(1)
    hash_match = re.search(r"#([a-z]{0,3}\d+)\b", name_text, re.IGNORECASE)
    if hash_match:
        return hash_match.group(1)
    return None


def _score_finish_match(subtype: str | None, finish_hint: str | None) -> int:
    if not finish_hint:
        return 0
    if not subtype:
        return 0

    sub_low = subtype.strip().lower()
    hint_low = finish_hint.strip().lower()
    if sub_low == hint_low:
        return 100

    aliases = {
        "holo": "holofoil",
        "holofoil": "holofoil",
        "reverse": "reverse holofoil",
        "reverse holo": "reverse holofoil",
        "reverse holofoil": "reverse holofoil",
        "non-holo": "normal",
        "non holo": "normal",
        "normal": "normal",
    }
    normalized_hint = aliases.get(hint_low, hint_low)
    if sub_low == normalized_hint:
        return 90

    hint_tokens = set(_tokenize(normalized_hint))
    sub_tokens = set(_tokenize(sub_low))
    if hint_tokens and hint_tokens.issubset(sub_tokens):
        # Prefer shorter exact-ish subtypes (e.g. "Holofoil" over "1st Edition Holofoil")
        return 60 - max(0, len(sub_tokens) - len(hint_tokens)) * 10
    if hint_tokens & sub_tokens:
        return 20
    return 0


class TcgcsvClient:
    """Async client for TCGCSV Pokémon category (categoryId=3) with disk TTL caching."""

    def __init__(
        self,
        settings: Settings,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._http_client = http_client
        self._cache_dir = Path(settings.cache_dir) / "tcgcsv"
        self._base_url = TCGCSV_BASE_URL
        self._category_id = TCGCSV_POKEMON_CATEGORY_ID

    @property
    def cache_dir(self) -> Path:
        return self._cache_dir

    def _is_cache_fresh(self, path: Path) -> bool:
        if self._settings.tcgcsv_cache_ttl_hours <= 0:
            return False
        if not path.exists():
            return False
        try:
            age_seconds = time.time() - path.stat().st_mtime
        except OSError:
            return False
        return age_seconds < self._settings.tcgcsv_cache_ttl_hours * 3600

    def _read_cache(self, path: Path) -> list[dict[str, Any]] | None:
        if not self._is_cache_fresh(path):
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Failed to read TCGCSV cache file %s: %s", path, exc)
            return None
        if isinstance(raw, list):
            return [item for item in raw if isinstance(item, dict)]
        if isinstance(raw, dict) and isinstance(raw.get("results"), list):
            return [item for item in raw["results"] if isinstance(item, dict)]
        return None

    def _write_cache(self, path: Path, results: list[dict[str, Any]]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"results": results}, ensure_ascii=False)
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp_", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp_name, path)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    async def _fetch_results(
        self,
        url: str,
        *,
        allow_404: bool = False,
    ) -> list[dict[str, Any]]:
        headers = {"User-Agent": self._settings.tcgcsv_user_agent}
        if self._http_client is not None:
            response = await self._http_client.get(url, headers=headers)
        else:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.get(url, headers=headers)

        if allow_404 and response.status_code == 404:
            return []
        response.raise_for_status()
        data = response.json()
        if isinstance(data, dict):
            results = data.get("results", [])
            if isinstance(results, list):
                return [item for item in results if isinstance(item, dict)]
            return []
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        return []

    async def get_groups(self) -> list[dict[str, Any]]:
        """Fetch Pokémon groups (sets) with disk caching."""
        cache_path = self._cache_dir / "groups.json"
        cached = self._read_cache(cache_path)
        if cached is not None:
            return cached

        url = f"{self._base_url}/{self._category_id}/groups"
        results = await self._fetch_results(url)
        self._write_cache(cache_path, results)
        return results

    async def get_products(self, group_id: int) -> list[dict[str, Any]]:
        """Fetch products for a Pokémon groupId with disk caching."""
        cache_path = self._cache_dir / f"group_{group_id}_products.json"
        cached = self._read_cache(cache_path)
        if cached is not None:
            return cached

        url = f"{self._base_url}/{self._category_id}/{group_id}/products"
        results = await self._fetch_results(url, allow_404=True)
        self._write_cache(cache_path, results)
        return results

    async def get_prices(self, group_id: int) -> list[dict[str, Any]]:
        """Fetch market prices for a Pokémon groupId with disk caching."""
        cache_path = self._cache_dir / f"group_{group_id}_prices.json"
        cached = self._read_cache(cache_path)
        if cached is not None:
            return cached

        url = f"{self._base_url}/{self._category_id}/{group_id}/prices"
        results = await self._fetch_results(url, allow_404=True)
        self._write_cache(cache_path, results)
        return results

    def _match_candidate_groups(
        self,
        groups: list[dict[str, Any]],
        query: str,
        set_hint: str | None = None,
        max_groups: int = 3,
    ) -> list[tuple[dict[str, Any], float]]:
        query_tokens = [t for t in _tokenize(query) if t not in _STOPWORDS]
        query_token_set = set(query_tokens)
        hint_clean = set_hint.strip().lower() if set_hint else ""
        hint_tokens = [t for t in _tokenize(hint_clean) if t not in _STOPWORDS]
        hint_token_set = set(hint_tokens)

        scored: list[tuple[float, int, dict[str, Any]]] = []
        for group in groups:
            group_id = group.get("groupId")
            if group_id is None:
                continue
            name = str(group.get("name", "")).strip()
            abbr = str(group.get("abbreviation") or "").strip()
            name_low = name.lower()
            abbr_low = abbr.lower()
            name_tokens = [t for t in _tokenize(name) if t not in _STOPWORDS]
            name_token_set = set(name_tokens)

            score = 0.0
            if hint_clean:
                if hint_clean == abbr_low or hint_clean == name_low:
                    score += 120.0
                elif hint_clean in name_low or (abbr_low and hint_clean in abbr_low):
                    score += 70.0
                elif name_low and name_low in hint_clean:
                    score += 60.0

                if hint_token_set:
                    group_tokens = name_token_set | ({abbr_low} if abbr_low else set())
                    overlap = hint_token_set & group_tokens
                    if overlap:
                        coverage = len(overlap) / len(hint_token_set)
                        score += 20.0 * len(overlap) + 25.0 * coverage

            if query_token_set:
                if abbr_low and len(abbr_low) >= 2 and abbr_low in query_token_set:
                    score += 35.0
                overlap = {t for t in (query_token_set & name_token_set) if len(t) >= 2}
                if overlap:
                    score += 12.0 * len(overlap)
                    if name_token_set and name_token_set.issubset(query_token_set):
                        score += 20.0

            if score > 0:
                try:
                    gid_int = int(group_id)
                except (TypeError, ValueError):
                    continue
                scored.append((score, gid_int, group))

        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [(group, score) for score, _, group in scored[:max_groups]]

    def _score_product(
        self,
        product: dict[str, Any],
        query: str,
        query_tokens: set[str],
        group_tokens: set[str],
        card_number: str | None,
    ) -> float:
        name = str(product.get("name", "")).strip()
        clean_name = str(product.get("cleanName") or "").strip()
        if not name and not clean_name:
            return 0.0

        product_tokens = set(_tokenize(f"{name} {clean_name}")) - _STOPWORDS
        if not product_tokens:
            return 0.0

        # Prefer non-group query tokens when scoring the card itself.
        card_query_tokens = query_tokens - group_tokens
        effective_query_tokens = card_query_tokens if card_query_tokens else query_tokens

        overlap = effective_query_tokens & product_tokens
        prod_number = _extract_product_number(product)
        if not overlap:
            # Allow matching solely by card number if explicitly provided and exact.
            if not (card_number and prod_number and _numbers_match(card_number, prod_number)):
                return 0.0

        score = 15.0 * len(overlap)
        if effective_query_tokens:
            score += 20.0 * (len(overlap) / len(effective_query_tokens))

        name_only_tokens = set(_tokenize(clean_name or name)) - _STOPWORDS
        if name_only_tokens and name_only_tokens.issubset(effective_query_tokens):
            score += 25.0

        if card_number:
            if prod_number and _numbers_match(card_number, prod_number):
                score += 60.0
            elif prod_number:
                score -= 30.0
            else:
                # Check if raw number tokens appear in product name
                _, norm_num = _normalize_card_number(card_number)
                if norm_num and norm_num in product_tokens:
                    score += 30.0
        elif prod_number:
            # Check if raw query contains a card number that matches
            for match in _CARD_NUMBER_RE.findall(query):
                if _numbers_match(match, prod_number):
                    score += 40.0
                    break

        return score

    async def search_pokemon_comps(
        self,
        query: str,
        set_hint: str | None = None,
        card_number: str | None = None,
        finish_hint: str | None = None,
        max_groups: int = 3,
    ) -> list[CompEntry]:
        """Search TCGCSV Pokémon catalog and prices for matching card comps."""
        groups = await self.get_groups()
        candidate_groups = self._match_candidate_groups(
            groups=groups,
            query=query,
            set_hint=set_hint,
            max_groups=max_groups,
        )
        if not candidate_groups:
            return []

        query_tokens = set(_tokenize(query)) - _STOPWORDS
        hint_tokens = set(_tokenize(set_hint)) - _STOPWORDS if set_hint else set()

        scored_entries: list[tuple[float, int, CompEntry]] = []

        for group, group_score in candidate_groups:
            group_id = int(group["groupId"])
            group_name = str(group.get("name", ""))
            group_abbr = str(group.get("abbreviation") or "")
            group_tokens = (set(_tokenize(f"{group_name} {group_abbr}")) | hint_tokens) - _STOPWORDS

            try:
                products = await self.get_products(group_id)
                prices = await self.get_prices(group_id)
            except httpx.HTTPError as exc:
                logger.warning("Failed to fetch TCGCSV data for group %s: %s", group_id, exc)
                continue

            prices_by_product: dict[int, list[dict[str, Any]]] = {}
            for price_row in prices:
                pid = price_row.get("productId")
                if pid is None:
                    continue
                try:
                    pid_int = int(pid)
                except (TypeError, ValueError):
                    continue
                prices_by_product.setdefault(pid_int, []).append(price_row)

            for product in products:
                pid = product.get("productId")
                if pid is None:
                    continue
                try:
                    pid_int = int(pid)
                except (TypeError, ValueError):
                    continue

                product_prices = prices_by_product.get(pid_int)
                if not product_prices:
                    continue

                product_score = self._score_product(
                    product=product,
                    query=query,
                    query_tokens=query_tokens,
                    group_tokens=group_tokens,
                    card_number=card_number,
                )
                if product_score <= 0:
                    continue

                title = str(product.get("name") or product.get("cleanName") or "").strip()
                url = product.get("url")
                if url is not None:
                    url = str(url)

                for price_row in product_prices:
                    market_price = _to_float(price_row.get("marketPrice"))
                    low_price = _to_float(price_row.get("lowPrice"))
                    mid_price = _to_float(price_row.get("midPrice"))

                    effective_price = (
                        market_price
                        if market_price is not None and market_price > 0
                        else (
                            mid_price
                            if mid_price is not None and mid_price > 0
                            else low_price
                        )
                    )
                    if effective_price is None or effective_price <= 0:
                        continue

                    subtype = price_row.get("subTypeName")
                    if subtype is not None:
                        subtype = str(subtype)

                    finish_score = _score_finish_match(subtype, finish_hint)
                    total_score = product_score + (group_score * 0.25) + (finish_score * 0.5)

                    entry = CompEntry(
                        source="tcgcsv",
                        title=title,
                        price=round(effective_price, 2),
                        currency="USD",
                        subtype=subtype,
                        url=url,
                        low_price=round(low_price, 2) if low_price is not None else None,
                        mid_price=round(mid_price, 2) if mid_price is not None else None,
                        market_price=round(market_price, 2) if market_price is not None else None,
                    )
                    scored_entries.append((total_score, finish_score, entry))

        scored_entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [entry for _, _, entry in scored_entries[:15]]
