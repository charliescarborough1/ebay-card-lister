# eBay Card Lister MCP

Python MCP server (streamable HTTP on Cloud Run) for listing Pokémon and sports card singles (raw and graded) on eBay US.

> **Before you use it:** in production, `publish` creates real listings on your eBay account. Start in the sandbox. You deploy your own copy with your own eBay and Google credentials; there is no shared hosted service. Not affiliated with or endorsed by eBay.

**Goal:** Photos in → cropped & paired previews → Claude identifies cards & checks comps → human-reviewed drafts → publish **only** on explicit confirmation.

## Architecture

- **MCP Server (`src/ebay_lister/server.py`, `tools.py`)**: FastMCP streamable HTTP server with Google OAuth (`AllowlistedGoogleProvider`) restricted to your allowlisted Google email(s).
- **Storage & Intake (`src/ebay_lister/storage/`)**:
  - `GCSStorageBackend` (signed V4 PUT URLs for Feeder A, `batches/<batch_id>/manifest.json`) and `LocalStorageBackend` (for local dev/testing).
  - `DriveInboxPuller` for Feeder B (phone → Google Drive inbox → staging bucket with deduplication).
- **OpenCV Cropping (`src/ebay_lister/imaging/cropper.py`)**:
  - Dark-background card quadrilateral detection, 2.5×3.5 perspective warp for raw singles, full-slab preservation (including top label) for graded slabs, light luminance auto-levels without hiding flaws, subfolder or alternating front/back pairing, ~1000 px previews, and explicit flagging of failed crops.
- **eBay API Layer (`src/ebay_lister/ebay/`)**:
  - `EbayTokenManager` (`EBAY_ENV=sandbox|production`, user refresh token + app client_credentials with caching).
  - `EbayClient` covering Account, Inventory, Taxonomy, Metadata, Commerce Media (`createImageFromFile`), and Browse APIs.
  - `ListingRequirementsService` caching required/recommended item specifics and numeric condition descriptor IDs from `getItemConditionPolicies` (never hardcoded).
  - `ListingService` with idempotent SKU generation (`PKM-<SET>-<NUM>-<SEQ>`, `SPT-<YEAR>-<SET>-<NUM>-<SEQ>`), shipping preset rules (`Standard Envelope` < \$20 raw, `Ground Advantage` >= \$20 or graded, `Ground Advantage Insured` >= threshold), idempotent draft creation/updates, and strict `confirm=True` publish guard.
- **Pricing & Comps (`src/ebay_lister/pricing/`)**:
  - `TcgcsvClient` (Pokémon category `3`, 24h local cache, custom `User-Agent`).
  - `CompsService` anchoring Pokémon to TCGCSV + eBay Browse cross-check, and Sports to active eBay comps with mandatory low-confidence review flag. Never invents a price when no comps exist.
- **Feeder A Local CLI (`src/ebay_lister/feeder_cli.py`)**: Scans local photo folders, uploads to signed PUT URLs, moves published photos into `listed/`, and appends to `listings.csv`.

## MCP Tools

| Tool | Purpose |
|---|---|
| `setup_check()` | Verifies eBay token, business policies opt-in, inventory location, and storage |
| `get_upload_urls(count, batch_id?)` | Short-lived signed PUT URLs for staging raw photos |
| `pull_drive_inbox(batch_id?)` | Pulls new photos from the shared Google Drive inbox |
| `prep_images(batch_id, max_cards=10, offset=0)` | Crops, pairs, writes full crops & manifest, returns downscaled image previews |
| `suggest_category(text)` | Leaf category suggestions via Taxonomy API |
| `get_listing_requirements(category_id)` | Cached required/recommended aspects and condition descriptor IDs |
| `find_comps(query, category_id, ...)` | Returns price comps evidence, suggested price, and confidence flags |
| `list_policies()` | Lists shipping, return, and payment policies + resolved shipping presets |
| `create_draft(card)` | Uploads cropped photos to eBay, creates inventory item and unpublished offer |
| `update_draft(sku, changes, batch_id?)` | Edits an unpublished draft offer/item |
| `publish(offer_ids, confirm=False, batch_id?)` | Publishes approved drafts (requires `confirm=True`) |
| `batch_status(batch_id)` | Summarizes staged/prepped/drafted/published/failed status from `manifest.json` |

## Local Development & Testing

```bash
git clone https://github.com/charliescarborough1/ebay-card-lister.git
cd ebay-card-lister
uv sync
uv run pytest -v
uv run ruff check src tests scripts
```

Run locally without OAuth using local filesystem storage:

```bash
cp .env.example .env
# Edit .env: set AUTH_ENABLED=false, STORAGE_BACKEND=local, and your eBay sandbox creds
uv run ebay-lister-server
```

## Wiring Up GCP & eBay Sandbox (Deployment)

1. **Obtain eBay Sandbox Refresh Token** (one-time):
   ```bash
   EBAY_ENV=sandbox EBAY_CLIENT_ID=... EBAY_CLIENT_SECRET=... EBAY_RU_NAME=... \
     uv run python scripts/ebay_oauth_helper.py
   ```
2. **Store secrets in Google Cloud Secret Manager** (prefix with `sandbox-` for sandbox, unprefixed for production):
   - `sandbox-ebay-client-id`, `sandbox-ebay-client-secret`, `sandbox-ebay-refresh-token`
   - `google-oauth-client-id`, `google-oauth-client-secret`, `mcp-jwt-signing-key`
   - `ebay-notification-verification-token` (for Phase 7 production cutover)
3. **Run the Phase 2 Sandbox Smoke Test** (optional local verification):
   ```bash
   uv run python scripts/sandbox_smoke_test.py
   ```
4. **Deploy to Cloud Run**:
   ```bash
   GCP_PROJECT_ID=your-project \
   GCS_BUCKET_NAME=your-staging-bucket \
   ALLOWED_GOOGLE_EMAILS=you@gmail.com \
   DRIVE_INBOX_FOLDER_ID=your-folder-id \
   EBAY_ENV=sandbox \
   bash scripts/deploy_cloud_run.sh
   ```
   The deploy script accepts only one address in `ALLOWED_GOOGLE_EMAILS`, because `gcloud` splits its settings on commas.

5. **Add Google OAuth Redirect URI**: Add `https://<your-cloud-run-url>/auth/callback` to your Google OAuth 2.0 Web Client ID in GCP Console.
6. **Connect in Claude**: Add `https://<your-cloud-run-url>/mcp` as a Custom Connector in Claude (web/desktop — it automatically syncs to the phone app).
7. **Feeder A (Desktop Photo Folder)**: Copy `docs/CLAUDE.md.template` as `CLAUDE.md` into your local card photo folder.

## Phase 7: Production Cutover

1. Configure eBay Marketplace Account Deletion Notification pointing to `https://<your-cloud-run-url>/ebay/account-deletion` with your `EBAY_NOTIFICATION_VERIFICATION_TOKEN` (handled automatically by `server.py`).
2. Run `scripts/ebay_oauth_helper.py` with `EBAY_ENV=production` and store the production secrets in Secret Manager (`ebay-client-id`, `ebay-client-secret`, `ebay-refresh-token`).
3. Redeploy with `EBAY_ENV=production` and test with 3 low-value cards.

## License

[MIT](LICENSE)
