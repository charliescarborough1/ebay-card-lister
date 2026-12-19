"""Application configuration with environment variable and Secret Manager support."""

from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

POKEMON_CATEGORY_ID = "183454"
SPORTS_CATEGORY_ID = "261328"

# Secret Manager secret ID -> Settings attribute name
SECRET_MANAGER_MAPPING: dict[str, str] = {
    "ebay-client-id": "ebay_client_id",
    "ebay-client-secret": "ebay_client_secret",
    "ebay-refresh-token": "ebay_refresh_token",
    "google-oauth-client-id": "google_oauth_client_id",
    "google-oauth-client-secret": "google_oauth_client_secret",
    "mcp-jwt-signing-key": "jwt_signing_key",
    "ebay-notification-verification-token": "ebay_notification_verification_token",
}


class Settings(BaseSettings):
    """Typed configuration for the eBay Card Lister MCP server."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Server & OAuth (Phase 1)
    host: str = "0.0.0.0"
    port: int = 8080
    server_base_url: str = "http://localhost:8080"
    auth_enabled: bool = True
    google_oauth_client_id: str = ""
    google_oauth_client_secret: str = ""
    jwt_signing_key: str = ""
    allowed_google_emails: str = ""

    # Google Cloud (Phases 1, 3)
    gcp_project_id: str = ""
    gcs_bucket_name: str = ""
    storage_backend: Literal["gcs", "local"] = "gcs"
    local_storage_dir: Path = Path("./local_storage")
    drive_inbox_folder_id: str = ""
    use_secret_manager: bool = False
    signed_url_expiry_minutes: int = 15

    # eBay API (Phases 2, 4, 7)
    ebay_env: Literal["sandbox", "production"] = "sandbox"
    ebay_client_id: str = ""
    ebay_client_secret: str = ""
    ebay_refresh_token: str = ""
    ebay_ru_name: str = ""
    ebay_marketplace_id: str = "EBAY_US"
    ebay_merchant_location_key: str = "default"
    ebay_scopes: str = (
        "https://api.ebay.com/oauth/api_scope "
        "https://api.ebay.com/oauth/api_scope/sell.inventory "
        "https://api.ebay.com/oauth/api_scope/sell.account"
    )

    # Optional explicit policy ID overrides (auto-discovered via Account API if blank)
    ebay_payment_policy_id: str = ""
    ebay_return_policy_id: str = ""
    ebay_fulfillment_policy_standard_envelope_id: str = ""
    ebay_fulfillment_policy_ground_advantage_id: str = ""
    ebay_fulfillment_policy_insured_id: str = ""

    # Pricing & shipping rules (Phase 5)
    standard_envelope_max_price: float = Field(default=20.0, gt=0)
    insured_min_price: float = Field(default=100.0, gt=0)
    high_value_review_threshold: float = Field(default=75.0, gt=0)
    tcgcsv_user_agent: str = "eBayCardListerMCP/0.1.0"
    tcgcsv_cache_ttl_hours: int = 24
    cache_dir: Path = Path("./.cache/ebay_lister")

    # Phase 7: eBay Marketplace Account Deletion Notification
    ebay_notification_verification_token: str = ""
    ebay_notification_endpoint_url: str = ""

    @property
    def ebay_api_base_url(self) -> str:
        if self.ebay_env == "production":
            return "https://api.ebay.com"
        return "https://api.sandbox.ebay.com"

    @property
    def ebay_auth_base_url(self) -> str:
        if self.ebay_env == "production":
            return "https://auth.ebay.com"
        return "https://auth.sandbox.ebay.com"

    @property
    def ebay_media_base_url(self) -> str:
        if self.ebay_env == "production":
            return "https://apim.ebay.com"
        return "https://apim.sandbox.ebay.com"

    @property
    def allowed_google_email_set(self) -> set[str]:
        return {
            email.strip().lower()
            for email in self.allowed_google_emails.split(",")
            if email.strip()
        }

    def hydrate_from_secret_manager(self) -> None:
        """Populate unset secrets from Google Cloud Secret Manager when enabled."""
        if not self.use_secret_manager or not self.gcp_project_id:
            return
        try:
            from google.cloud import secretmanager
        except ImportError:
            logger.warning("google-cloud-secret-manager not installed; skipping hydration")
            return

        client = secretmanager.SecretManagerServiceClient()
        env_prefix = "" if self.ebay_env == "production" else "sandbox-"

        for secret_id, attr_name in SECRET_MANAGER_MAPPING.items():
            if getattr(self, attr_name, ""):
                continue  # Explicit env var takes precedence
            candidates = [f"{env_prefix}{secret_id}", secret_id] if env_prefix else [secret_id]
            for candidate in candidates:
                name = f"projects/{self.gcp_project_id}/secrets/{candidate}/versions/latest"
                try:
                    response = client.access_secret_version(request={"name": name})
                    value = response.payload.data.decode("utf-8").strip()
                    if value:
                        setattr(self, attr_name, value)
                        logger.info("Loaded secret '%s' for %s", candidate, attr_name)
                        break
                except Exception:
                    continue


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached Settings instance hydrated from env and Secret Manager."""
    settings = Settings()
    settings.hydrate_from_secret_manager()
    return settings
