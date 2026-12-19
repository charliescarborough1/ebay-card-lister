"""FastMCP streamable HTTP server with Google OAuth, health check, and eBay webhook."""

from __future__ import annotations

import hashlib
import logging

import uvicorn
from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from ebay_lister.auth import build_auth_provider
from ebay_lister.config import Settings, get_settings
from ebay_lister.tools import AppContainer, create_container, register_tools

logger = logging.getLogger(__name__)

SERVER_INSTRUCTIONS = """\
eBay Card Lister MCP server for Pokémon and sports card singles (US marketplace).
Workflow:
1. Call setup_check() before starting a batch.
2. Stage photos via get_upload_urls() (desktop) or pull_drive_inbox() (phone).
3. Call prep_images(batch_id) in chunks of ~10 cards to receive cropped front/back previews.
4. Identify each card from the images, then call suggest_category, get_listing_requirements,
   and find_comps.
5. Present a review table with title, condition, price, comps evidence, shipping preset, and flags.
6. Only call create_draft() for approved rows, and NEVER call publish() without explicit
   user confirmation naming the rows (confirm=True).
"""


def create_mcp_server(
    settings: Settings | None = None,
    container: AppContainer | None = None,
) -> FastMCP:
    """Create and configure the FastMCP server with OAuth, tools, and utility routes."""
    cfg = settings or get_settings()
    svc_container = container or create_container(cfg)
    auth_provider = build_auth_provider(cfg)

    mcp = FastMCP(
        name="eBay Card Lister",
        instructions=SERVER_INSTRUCTIONS,
        auth=auth_provider,
    )

    register_tools(mcp, svc_container)

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(_request: Request) -> Response:
        return JSONResponse(
            {
                "status": "ok",
                "ebay_env": cfg.ebay_env,
                "storage_backend": cfg.storage_backend,
                "auth_enabled": cfg.auth_enabled,
            }
        )

    @mcp.custom_route("/ebay/account-deletion", methods=["GET", "POST"])
    async def ebay_account_deletion(request: Request) -> Response:
        """Handle eBay Marketplace Account Deletion Notification webhook (Phase 7)."""
        if request.method == "GET":
            challenge_code = request.query_params.get("challenge_code", "")
            verification_token = cfg.ebay_notification_verification_token
            endpoint_url = (
                cfg.ebay_notification_endpoint_url
                or f"{cfg.server_base_url.rstrip('/')}/ebay/account-deletion"
            )
            if not challenge_code or not verification_token:
                return JSONResponse(
                    {"error": "Missing challenge_code or verification token"},
                    status_code=400,
                )
            digest = hashlib.sha256(
                f"{challenge_code}{verification_token}{endpoint_url}".encode()
            ).hexdigest()
            return JSONResponse({"challengeResponse": digest})

        # POST notification: this server stores no eBay buyer PII, so log and acknowledge 200 OK.
        body = await request.body()
        logger.info("Received eBay marketplace account deletion notification (%d bytes)", len(body))
        return JSONResponse({"status": "acknowledged"}, status_code=200)

    return mcp


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    settings = get_settings()
    mcp = create_mcp_server(settings=settings)
    app = mcp.http_app(transport="streamable-http")
    uvicorn.run(app, host=settings.host, port=settings.port)


if __name__ == "__main__":
    main()
