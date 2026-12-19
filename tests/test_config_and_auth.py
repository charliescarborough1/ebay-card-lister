"""Tests for configuration, Google OAuth email allowlist, and Feeder A CLI helpers."""

from __future__ import annotations

import csv
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastmcp.server.auth import AccessToken

from ebay_lister.auth import AllowlistedGoogleTokenVerifier, build_auth_provider
from ebay_lister.config import Settings
from ebay_lister.feeder_cli import (
    archive_published_photos,
    discover_new_photos,
    upload_photos_to_signed_urls,
)


def test_settings_env_urls() -> None:
    sandbox = Settings(ebay_env="sandbox", _env_file=None)
    assert sandbox.ebay_api_base_url == "https://api.sandbox.ebay.com"
    assert sandbox.ebay_auth_base_url == "https://auth.sandbox.ebay.com"
    assert sandbox.ebay_media_base_url == "https://apim.sandbox.ebay.com"

    prod = Settings(ebay_env="production", _env_file=None)
    assert prod.ebay_api_base_url == "https://api.ebay.com"
    assert prod.ebay_auth_base_url == "https://auth.ebay.com"
    assert prod.ebay_media_base_url == "https://apim.ebay.com"


def test_allowed_google_email_set() -> None:
    settings = Settings(
        allowed_google_emails=" Alice@Gmail.com , bob@example.com, ",
        _env_file=None,
    )
    assert settings.allowed_google_email_set == {"alice@gmail.com", "bob@example.com"}


def test_build_auth_provider_disabled() -> None:
    settings = Settings(auth_enabled=False, _env_file=None)
    assert build_auth_provider(settings) is None


def test_build_auth_provider_requires_credentials_and_allowlist() -> None:
    with pytest.raises(ValueError, match="GOOGLE_OAUTH_CLIENT_ID"):
        build_auth_provider(Settings(auth_enabled=True, _env_file=None))

    with pytest.raises(ValueError, match="ALLOWED_GOOGLE_EMAILS"):
        build_auth_provider(
            Settings(
                auth_enabled=True,
                google_oauth_client_id="cid",
                google_oauth_client_secret="csec",
                allowed_google_emails="",
                _env_file=None,
            )
        )


@pytest.mark.asyncio
async def test_allowlisted_google_token_verifier() -> None:
    verifier = AllowlistedGoogleTokenVerifier(allowed_emails={"owner@gmail.com"})

    allowed_token = AccessToken(
        token="tok-ok",
        client_id="sub-1",
        scopes=["openid", "email"],
        claims={"email": "OWNER@gmail.com", "email_verified": True},
    )
    denied_token = AccessToken(
        token="tok-nope",
        client_id="sub-2",
        scopes=["openid", "email"],
        claims={"email": "stranger@gmail.com", "email_verified": True},
    )
    unverified_token = AccessToken(
        token="tok-unverified",
        client_id="sub-3",
        scopes=["openid", "email"],
        claims={"email": "owner@gmail.com", "email_verified": False},
    )

    with patch(
        "fastmcp.server.auth.providers.google.GoogleTokenVerifier.verify_token",
        new=AsyncMock(side_effect=[allowed_token, denied_token, unverified_token, None]),
    ):
        assert await verifier.verify_token("tok-ok") is allowed_token
        assert await verifier.verify_token("tok-nope") is None
        assert await verifier.verify_token("tok-unverified") is None
        assert await verifier.verify_token("tok-invalid") is None


def test_feeder_cli_scan_upload_and_archive(tmp_path: Path) -> None:
    photo_dir = tmp_path / "photos"
    photo_dir.mkdir()
    (photo_dir / "01_front.jpg").write_bytes(b"front-bytes")
    (photo_dir / "02_back.jpg").write_bytes(b"back-bytes")
    (photo_dir / "notes.txt").write_text("ignore me")

    discovered = discover_new_photos(photo_dir)
    assert [p.name for p in discovered] == ["01_front.jpg", "02_back.jpg"]

    dest_dir = tmp_path / "staged"
    slots = [
        {
            "object_path": "batches/b1/raw/img_0001.jpg",
            "upload_url": f"file://{dest_dir / 'img_0001.jpg'}",
        },
        {
            "object_path": "batches/b1/raw/img_0002.jpg",
            "upload_url": f"file://{dest_dir / 'img_0002.jpg'}",
        },
    ]
    uploaded = upload_photos_to_signed_urls(discovered, slots)
    assert len(uploaded) == 2
    assert (dest_dir / "img_0001.jpg").read_bytes() == b"front-bytes"
    assert (dest_dir / "img_0002.jpg").read_bytes() == b"back-bytes"

    summary = archive_published_photos(
        photo_dir,
        [
            {
                "batch_id": "b1",
                "card_id": "card_001",
                "sku": "PKM-SV04-025-001",
                "offer_id": "off-1",
                "listing_id": "1234567890",
                "title": "2023 Pokemon Paradox Rift Pikachu 025",
                "price": 12.50,
                "shipping_preset": "standard_envelope",
                "front_photo": "01_front.jpg",
                "back_photo": "02_back.jpg",
            }
        ],
    )
    assert summary["moved_count"] == 2
    assert summary["rows_appended"] == 1
    assert not (photo_dir / "01_front.jpg").exists()
    assert (photo_dir / "listed" / "01_front.jpg").exists()
    assert (photo_dir / "listed" / "02_back.jpg").exists()

    with (photo_dir / "listings.csv").open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 1
    assert rows[0]["sku"] == "PKM-SV04-025-001"
    assert rows[0]["listing_id"] == "1234567890"
