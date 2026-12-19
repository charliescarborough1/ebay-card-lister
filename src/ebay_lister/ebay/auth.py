"""eBay OAuth 2.0 token management for user and application access tokens."""

from __future__ import annotations

import asyncio
import time

import httpx

from ebay_lister.config import Settings

_EXPIRY_MARGIN_SECONDS = 60.0
_APP_SCOPE = "https://api.ebay.com/oauth/api_scope"


class EbayTokenManager:
    """Manages cached eBay user and application OAuth access tokens."""

    def __init__(
        self,
        settings: Settings,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings
        self._client = http_client or httpx.AsyncClient(timeout=30.0)
        self._owns_client = http_client is None

        self._user_lock = asyncio.Lock()
        self._app_lock = asyncio.Lock()

        self._user_access_token: str | None = None
        self._user_token_expires_at: float = 0.0

        self._app_access_token: str | None = None
        self._app_token_expires_at: float = 0.0

    async def aclose(self) -> None:
        """Close the owned HTTP client if one was created internally."""
        if self._owns_client:
            await self._client.aclose()

    def _validate_client_credentials(self) -> None:
        if not self.settings.ebay_client_id or not self.settings.ebay_client_secret:
            raise ValueError("eBay client_id and client_secret must be configured.")

    @property
    def _token_url(self) -> str:
        return f"{self.settings.ebay_api_base_url}/identity/v1/oauth2/token"

    async def get_user_access_token(self, force_refresh: bool = False) -> str:
        """Return a cached or freshly refreshed user OAuth access token."""
        if (
            not force_refresh
            and self._user_access_token is not None
            and time.monotonic() < (self._user_token_expires_at - _EXPIRY_MARGIN_SECONDS)
        ):
            return self._user_access_token

        async with self._user_lock:
            if (
                not force_refresh
                and self._user_access_token is not None
                and time.monotonic() < (self._user_token_expires_at - _EXPIRY_MARGIN_SECONDS)
            ):
                return self._user_access_token

            self._validate_client_credentials()
            if not self.settings.ebay_refresh_token:
                raise ValueError("eBay refresh_token must be configured for user access tokens.")

            response = await self._client.post(
                self._token_url,
                auth=(self.settings.ebay_client_id, self.settings.ebay_client_secret),
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": self.settings.ebay_refresh_token,
                },
            )
            response.raise_for_status()
            payload = response.json()

            token = str(payload["access_token"])
            expires_in = float(payload.get("expires_in", 7200))
            self._user_access_token = token
            self._user_token_expires_at = time.monotonic() + expires_in
            return token

    async def get_app_access_token(self, force_refresh: bool = False) -> str:
        """Return a cached or freshly minted application OAuth access token."""
        if (
            not force_refresh
            and self._app_access_token is not None
            and time.monotonic() < (self._app_token_expires_at - _EXPIRY_MARGIN_SECONDS)
        ):
            return self._app_access_token

        async with self._app_lock:
            if (
                not force_refresh
                and self._app_access_token is not None
                and time.monotonic() < (self._app_token_expires_at - _EXPIRY_MARGIN_SECONDS)
            ):
                return self._app_access_token

            self._validate_client_credentials()

            response = await self._client.post(
                self._token_url,
                auth=(self.settings.ebay_client_id, self.settings.ebay_client_secret),
                data={
                    "grant_type": "client_credentials",
                    "scope": _APP_SCOPE,
                },
            )
            response.raise_for_status()
            payload = response.json()

            token = str(payload["access_token"])
            expires_in = float(payload.get("expires_in", 7200))
            self._app_access_token = token
            self._app_token_expires_at = time.monotonic() + expires_in
            return token
