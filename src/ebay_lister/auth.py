"""Google OAuth authentication with strict email allowlist enforcement for FastMCP."""

from __future__ import annotations

import logging
from typing import Any

from fastmcp.server.auth import AccessToken
from fastmcp.server.auth.providers.google import GoogleProvider, GoogleTokenVerifier

from ebay_lister.config import Settings

logger = logging.getLogger(__name__)


class AllowlistedGoogleTokenVerifier(GoogleTokenVerifier):
    """Google token verifier that rejects any user outside the configured email allowlist."""

    def __init__(
        self,
        *,
        allowed_emails: set[str],
        require_verified_email: bool = True,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.allowed_emails = {email.strip().lower() for email in allowed_emails if email.strip()}
        self.require_verified_email = require_verified_email

    def is_email_allowed(self, email: str | None, email_verified: Any = True) -> bool:
        if not self.allowed_emails:
            # Fail closed: if auth is enabled, at least one allowed email must be configured.
            return False
        if not email:
            return False
        if self.require_verified_email and email_verified not in (True, "true", "True", 1):
            return False
        return email.strip().lower() in self.allowed_emails

    async def verify_token(self, token: str) -> AccessToken | None:
        access_token = await super().verify_token(token)
        if access_token is None:
            return None

        claims = access_token.claims or {}
        email = claims.get("email")
        email_verified = claims.get("email_verified")

        if not self.is_email_allowed(email, email_verified):
            logger.warning(
                "Rejected OAuth token for unauthorized or unverified email: %s",
                email or "<missing>",
            )
            return None

        return access_token


class AllowlistedGoogleProvider(GoogleProvider):
    """FastMCP GoogleProvider restricted to an explicit set of Google email addresses."""

    def __init__(
        self,
        *,
        allowed_emails: set[str],
        require_verified_email: bool = True,
        **kwargs: Any,
    ) -> None:
        required_scopes = kwargs.get("required_scopes")
        if required_scopes is None:
            kwargs["required_scopes"] = ["openid", "email"]
        super().__init__(**kwargs)

        # Replace upstream token validator with our email-allowlisted verifier.
        self._token_validator = AllowlistedGoogleTokenVerifier(
            allowed_emails=allowed_emails,
            require_verified_email=require_verified_email,
            required_scopes=self._token_validator.required_scopes,
            timeout_seconds=self._token_validator.timeout_seconds,
            cache_ttl_seconds=kwargs.get("cache_ttl_seconds"),
            max_cache_size=kwargs.get("max_cache_size"),
            http_client=kwargs.get("http_client"),
            audience=kwargs.get("client_id"),
        )


def build_auth_provider(settings: Settings) -> AllowlistedGoogleProvider | None:
    """Build the FastMCP OAuth provider from Settings, or None if auth is disabled."""
    if not settings.auth_enabled:
        logger.warning("AUTH_ENABLED=false: running MCP server without OAuth (local dev only)")
        return None

    if not settings.google_oauth_client_id or not settings.google_oauth_client_secret:
        raise ValueError(
            "AUTH_ENABLED=true requires GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET."
        )

    allowed_emails = settings.allowed_google_email_set
    if not allowed_emails:
        raise ValueError(
            "AUTH_ENABLED=true requires ALLOWED_GOOGLE_EMAILS with at least one Google email."
        )

    return AllowlistedGoogleProvider(
        client_id=settings.google_oauth_client_id,
        client_secret=settings.google_oauth_client_secret,
        base_url=settings.server_base_url,
        jwt_signing_key=settings.jwt_signing_key or None,
        allowed_emails=allowed_emails,
        required_scopes=["openid", "email"],
        cache_ttl_seconds=300,
    )
