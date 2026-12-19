"""Async REST client for eBay Sell, Commerce, and Buy APIs."""

from __future__ import annotations

import mimetypes
from typing import Any
from urllib.parse import quote

import httpx

from ebay_lister.config import Settings
from ebay_lister.ebay.auth import EbayTokenManager


class EbayAPIError(Exception):
    """Structured error raised when an eBay REST endpoint returns an error response."""

    def __init__(
        self,
        status_code: int,
        message: str,
        errors: list[dict[str, Any]] | None = None,
    ) -> None:
        self.status_code = status_code
        self.message = message
        self.errors = errors or []
        super().__init__(f"eBay API error ({status_code}): {message}")


def _extract_error_details(response: httpx.Response) -> tuple[str, list[dict[str, Any]]]:
    """Extract a readable message and structured error list from an eBay error response."""
    errors: list[dict[str, Any]] = []
    message = ""
    try:
        payload = response.json()
    except ValueError:
        payload = None

    if isinstance(payload, dict):
        raw_errors = payload.get("errors")
        if isinstance(raw_errors, list):
            errors = [err for err in raw_errors if isinstance(err, dict)]
            if errors:
                first = errors[0]
                message = str(
                    first.get("longMessage")
                    or first.get("message")
                    or first.get("errorId")
                    or ""
                )
        if not message:
            message = str(
                payload.get("error_description")
                or payload.get("message")
                or payload.get("error")
                or ""
            )

    if not message:
        message = response.text.strip() or f"HTTP {response.status_code}"
    return message, errors


class EbayClient:
    """Async REST client wrapping httpx.AsyncClient and EbayTokenManager."""

    def __init__(
        self,
        settings: Settings,
        token_manager: EbayTokenManager | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings
        self._client = http_client or httpx.AsyncClient(timeout=30.0)
        self._owns_client = http_client is None
        self.token_manager = token_manager or EbayTokenManager(
            settings, http_client=self._client
        )
        self._category_tree_cache: dict[str, str] = {}

    async def aclose(self) -> None:
        """Close owned HTTP resources."""
        if self._owns_client:
            await self._client.aclose()

    def _marketplace(self, marketplace_id: str | None) -> str:
        return marketplace_id or self.settings.ebay_marketplace_id

    async def _request(
        self,
        method: str,
        url: str,
        *,
        use_app_token: bool = False,
        allow_404: bool = False,
        headers: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        token = (
            await self.token_manager.get_app_access_token()
            if use_app_token
            else await self.token_manager.get_user_access_token()
        )
        req_headers: dict[str, str] = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }
        if headers:
            req_headers.update(headers)

        response = await self._client.request(method, url, headers=req_headers, **kwargs)

        if response.status_code == 401:
            token = (
                await self.token_manager.get_app_access_token(force_refresh=True)
                if use_app_token
                else await self.token_manager.get_user_access_token(force_refresh=True)
            )
            req_headers["Authorization"] = f"Bearer {token}"
            response = await self._client.request(method, url, headers=req_headers, **kwargs)

        if allow_404 and response.status_code == 404:
            return response

        if response.status_code >= 400:
            message, errors = _extract_error_details(response)
            raise EbayAPIError(
                status_code=response.status_code,
                message=message,
                errors=errors,
            )

        return response

    # ------------------------------------------------------------------
    # Account API
    # ------------------------------------------------------------------

    async def get_opted_in_programs(self) -> list[str]:
        """Return program types the seller account has opted into."""
        url = f"{self.settings.ebay_api_base_url}/sell/account/v1/program/get_opted_in_programs"
        response = await self._request("GET", url)
        data = response.json()
        return [
            str(item["programType"])
            for item in data.get("programs", [])
            if isinstance(item, dict) and item.get("programType")
        ]

    async def get_fulfillment_policies(
        self, marketplace_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Return seller fulfillment policies for the marketplace."""
        mp = self._marketplace(marketplace_id)
        url = f"{self.settings.ebay_api_base_url}/sell/account/v1/fulfillment_policy"
        response = await self._request("GET", url, params={"marketplace_id": mp})
        data = response.json()
        return list(data.get("fulfillmentPolicies", []))

    async def get_payment_policies(
        self, marketplace_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Return seller payment policies for the marketplace."""
        mp = self._marketplace(marketplace_id)
        url = f"{self.settings.ebay_api_base_url}/sell/account/v1/payment_policy"
        response = await self._request("GET", url, params={"marketplace_id": mp})
        data = response.json()
        return list(data.get("paymentPolicies", []))

    async def get_return_policies(
        self, marketplace_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Return seller return policies for the marketplace."""
        mp = self._marketplace(marketplace_id)
        url = f"{self.settings.ebay_api_base_url}/sell/account/v1/return_policy"
        response = await self._request("GET", url, params={"marketplace_id": mp})
        data = response.json()
        return list(data.get("returnPolicies", []))

    # ------------------------------------------------------------------
    # Inventory & Media APIs
    # ------------------------------------------------------------------

    async def get_inventory_location(
        self, merchant_location_key: str
    ) -> dict[str, Any] | None:
        """Fetch an inventory location by key, or return None if not found (404)."""
        encoded_key = quote(merchant_location_key, safe="")
        url = f"{self.settings.ebay_api_base_url}/sell/inventory/v1/location/{encoded_key}"
        response = await self._request("GET", url, allow_404=True)
        if response.status_code == 404:
            return None
        return dict(response.json())

    async def create_image_from_file(
        self, image_bytes: bytes, filename: str = "card.jpg"
    ) -> str:
        """Upload an image file to eBay Media API and return its hosted URL."""
        url = (
            f"{self.settings.ebay_media_base_url}"
            "/commerce/media/v1_beta/image/create_image_from_file"
        )
        mime_type, _ = mimetypes.guess_type(filename)
        if not mime_type or not mime_type.startswith("image/"):
            mime_type = "image/jpeg"

        response = await self._request(
            "POST",
            url,
            files={"image": (filename, image_bytes, mime_type)},
        )

        image_url: str | None = None
        if response.content:
            try:
                data = response.json()
                if isinstance(data, dict) and data.get("imageUrl"):
                    image_url = str(data["imageUrl"])
            except ValueError:
                pass

        if not image_url:
            location = response.headers.get("Location") or response.headers.get("location")
            if location:
                image_url = str(location)

        if not image_url:
            raise EbayAPIError(
                status_code=response.status_code,
                message="Media API did not return an imageUrl or Location header.",
            )
        return image_url

    async def create_or_replace_inventory_item(
        self, sku: str, payload: dict[str, Any]
    ) -> None:
        """Create or replace an inventory item for the given SKU."""
        encoded_sku = quote(sku, safe="")
        url = f"{self.settings.ebay_api_base_url}/sell/inventory/v1/inventory_item/{encoded_sku}"
        await self._request(
            "PUT",
            url,
            headers={"Content-Language": "en-US"},
            json=payload,
        )

    async def create_offer(self, payload: dict[str, Any]) -> str:
        """Create an unpublished offer and return its offerId."""
        url = f"{self.settings.ebay_api_base_url}/sell/inventory/v1/offer"
        response = await self._request(
            "POST",
            url,
            headers={"Content-Language": "en-US"},
            json=payload,
        )
        data = response.json()
        return str(data["offerId"])

    async def update_offer(self, offer_id: str, payload: dict[str, Any]) -> None:
        """Update an existing offer by offer_id."""
        encoded_id = quote(offer_id, safe="")
        url = f"{self.settings.ebay_api_base_url}/sell/inventory/v1/offer/{encoded_id}"
        await self._request(
            "PUT",
            url,
            headers={"Content-Language": "en-US"},
            json=payload,
        )

    async def get_offer(self, offer_id: str) -> dict[str, Any]:
        """Retrieve a single offer by offer_id."""
        encoded_id = quote(offer_id, safe="")
        url = f"{self.settings.ebay_api_base_url}/sell/inventory/v1/offer/{encoded_id}"
        response = await self._request("GET", url)
        return dict(response.json())

    async def get_offers_by_sku(self, sku: str) -> list[dict[str, Any]]:
        """Retrieve all offers for a SKU, returning an empty list on 404."""
        url = f"{self.settings.ebay_api_base_url}/sell/inventory/v1/offer"
        response = await self._request("GET", url, params={"sku": sku}, allow_404=True)
        if response.status_code == 404:
            return []
        data = response.json()
        return list(data.get("offers", []))

    async def publish_offer(self, offer_id: str) -> str:
        """Publish an unpublished offer and return the resulting listingId."""
        encoded_id = quote(offer_id, safe="")
        url = f"{self.settings.ebay_api_base_url}/sell/inventory/v1/offer/{encoded_id}/publish"
        response = await self._request("POST", url)
        data = response.json()
        return str(data["listingId"])

    # ------------------------------------------------------------------
    # Taxonomy, Metadata & Browse APIs
    # ------------------------------------------------------------------

    async def get_default_category_tree_id(
        self, marketplace_id: str | None = None
    ) -> str:
        """Get and cache the default category tree ID for a marketplace."""
        mp = self._marketplace(marketplace_id)
        if mp in self._category_tree_cache:
            return self._category_tree_cache[mp]

        url = f"{self.settings.ebay_api_base_url}/commerce/taxonomy/v1/get_default_category_tree_id"
        response = await self._request(
            "GET",
            url,
            use_app_token=True,
            params={"marketplace_id": mp},
        )
        data = response.json()
        tree_id = str(data["categoryTreeId"])
        self._category_tree_cache[mp] = tree_id
        return tree_id

    async def get_category_suggestions(
        self, query: str, marketplace_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Suggest categories matching a text query."""
        mp = self._marketplace(marketplace_id)
        tree_id = await self.get_default_category_tree_id(mp)
        encoded_tree = quote(tree_id, safe="")
        url = (
            f"{self.settings.ebay_api_base_url}"
            f"/commerce/taxonomy/v1/category_tree/{encoded_tree}/get_category_suggestions"
        )
        response = await self._request(
            "GET",
            url,
            use_app_token=True,
            params={"q": query},
        )
        data = response.json()
        return list(data.get("categorySuggestions", []))

    async def get_item_aspects_for_category(
        self, category_id: str, marketplace_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Fetch item aspect definitions for a leaf category."""
        mp = self._marketplace(marketplace_id)
        tree_id = await self.get_default_category_tree_id(mp)
        encoded_tree = quote(tree_id, safe="")
        url = (
            f"{self.settings.ebay_api_base_url}"
            f"/commerce/taxonomy/v1/category_tree/{encoded_tree}/get_item_aspects_for_category"
        )
        response = await self._request(
            "GET",
            url,
            use_app_token=True,
            params={"category_id": category_id},
        )
        data = response.json()
        return list(data.get("aspects", []))

    async def get_item_condition_policies(
        self, category_id: str, marketplace_id: str | None = None
    ) -> dict[str, Any]:
        """Fetch item condition policies and descriptor IDs for a category."""
        mp = self._marketplace(marketplace_id)
        encoded_mp = quote(mp, safe="")
        url = (
            f"{self.settings.ebay_api_base_url}"
            f"/sell/metadata/v1/marketplace/{encoded_mp}/get_item_condition_policies"
        )
        response = await self._request(
            "GET",
            url,
            use_app_token=True,
            params={"filter": f"categoryIds:{category_id}"},
        )
        return dict(response.json())

    async def search_active_listings(
        self,
        query: str,
        category_id: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Search active eBay listings via the Browse API."""
        url = f"{self.settings.ebay_api_base_url}/buy/browse/v1/item_summary/search"
        params: dict[str, Any] = {"q": query, "limit": limit}
        if category_id:
            params["category_ids"] = category_id

        response = await self._request(
            "GET",
            url,
            use_app_token=True,
            headers={"X-EBAY-C-MARKETPLACE-ID": self.settings.ebay_marketplace_id},
            params=params,
        )
        data = response.json()
        return list(data.get("itemSummaries", []))
