#!/usr/bin/env python3
"""One-time eBay OAuth2 user consent helper to obtain a refresh token.

Usage:
    EBAY_ENV=sandbox EBAY_CLIENT_ID=... EBAY_CLIENT_SECRET=... EBAY_RU_NAME=... \
        uv run python scripts/ebay_oauth_helper.py
"""

from __future__ import annotations

import base64
import urllib.parse

import httpx

from ebay_lister.config import Settings


def main() -> None:
    settings = Settings()
    if not settings.ebay_client_id or not settings.ebay_client_secret or not settings.ebay_ru_name:
        raise SystemExit(
            "Set EBAY_CLIENT_ID, EBAY_CLIENT_SECRET, and EBAY_RU_NAME in your environment or .env."
        )

    params = urllib.parse.urlencode(
        {
            "client_id": settings.ebay_client_id,
            "response_type": "code",
            "redirect_uri": settings.ebay_ru_name,
            "scope": settings.ebay_scopes,
        }
    )
    consent_url = f"{settings.ebay_auth_base_url}/oauth2/authorize?{params}"
    print(f"\n1. Open this URL in your browser ({settings.ebay_env}):\n\n{consent_url}\n")
    print("2. Sign in and approve consent. Copy the 'code' query parameter from the redirect URL.")
    auth_code = input("\nPaste authorization code here: ").strip()
    if not auth_code:
        raise SystemExit("No authorization code provided.")

    auth_code = urllib.parse.unquote(auth_code)
    basic = base64.b64encode(
        f"{settings.ebay_client_id}:{settings.ebay_client_secret}".encode()
    ).decode()

    resp = httpx.post(
        f"{settings.ebay_api_base_url}/identity/v1/oauth2/token",
        headers={
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data={
            "grant_type": "authorization_code",
            "code": auth_code,
            "redirect_uri": settings.ebay_ru_name,
        },
        timeout=30.0,
    )
    resp.raise_for_status()
    payload = resp.json()
    print("\nSuccess! Store this refresh token in Google Cloud Secret Manager:")
    print(f"  EBAY_REFRESH_TOKEN={payload.get('refresh_token', '')}")
    print(f"  refresh_token_expires_in={payload.get('refresh_token_expires_in')}s")


if __name__ == "__main__":
    main()
