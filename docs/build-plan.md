# eBay Card Lister MCP: Build Steps and Orchestration Workflow

Scope: Pokémon and sports card singles (raw and graded), US marketplace.
Goal: photos in, reviewed eBay drafts out, publish only on explicit approval.

---

## 1. Architecture

| Piece | What it does | Where it runs |
|---|---|---|
| MCP server (Python, streamable HTTP) | All eBay calls, cropping, comps, draft and publish tools | Cloud Run |
| OAuth on the server | Only your Google login can call the tools | Cloud Run |
| Staging bucket | Raw photos, cropped photos, batch manifests | Cloud Storage |
| Secret Manager | eBay client ID/secret, eBay refresh token, signing keys | Google Cloud |
| Claude (any device) | Reads the cropped images, identifies the card, writes title and description, drives the tools | Claude app or Claude Code |
| Intake feeder A | Claude Code in the photo folder uploads through signed URLs | Your Mac or PC |
| Intake feeder B | Google Drive inbox folder, pulled by the server | Phone |

Design rules:

- The server never guesses what a card is. It returns images, and Claude identifies them.
- The server never invents a price. Every price comes back with the comps it was based on.
- eBay credentials live only in the cloud. Local machines only ever get short-lived upload links.
- Creating a draft and publishing it are two separate tools.

```mermaid
flowchart LR
  A[Claude Code in photo folder] -->|signed URL upload| B[(Staging bucket)]
  D[Phone -> Drive inbox] -->|server pulls| B
  B --> C[prep_images: crop + pair]
  C --> E[Claude identifies card]
  E --> F[category / aspects / condition]
  F --> G[find_comps -> price]
  G --> H[Review table]
  H -->|approved| I[create_draft]
  I -->|explicit OK| J[publish]
  J --> K[Manifest + log]
```

---

## 2. One-time prerequisites

1. **eBay developer account**: sandbox keyset first, production keyset later.
2. **eBay user consent**: run the authorization code flow once with the selling scopes (`sell.inventory`, `sell.account`). eBay uses the RuName as the `redirect_uri`, not a raw URL. Store the refresh token in Secret Manager.
3. **Business policies**: opt the seller account in, then create payment, return, and fulfillment policies (see section 6 for the shipping presets).
4. **Inventory location**: create one with `createInventoryLocation` (postal code and country are enough).
5. **Google Cloud project**: enable Cloud Run, Cloud Storage, Secret Manager, and the Drive API.
6. **Staging bucket**: with a lifecycle rule that deletes raw uploads after 30 days.
7. **Drive inbox folder**: shared with the server's service account.

---

## 3. MCP tools

| Tool | Purpose | eBay / cloud calls |
|---|---|---|
| `setup_check()` | Confirms token, policies, and location are in place | Account API, Inventory API |
| `get_upload_urls(count, batch_id?)` | Short-lived signed upload links for a new or existing batch | Cloud Storage |
| `pull_drive_inbox()` | Copies new Drive photos into a batch | Drive API |
| `prep_images(batch_id)` | Crops, straightens, pairs front and back, returns downscaled images | Server-side OpenCV |
| `suggest_category(text)` | Leaf category suggestions | Taxonomy `getCategorySuggestions` |
| `get_listing_requirements(category_id)` | Required and recommended item specifics plus condition options (cached) | Taxonomy `getItemAspectsForCategory`, Metadata `getItemConditionPolicies` |
| `find_comps(query, category_id)` | Price evidence | tcgcsv (Pokémon), Browse API active listings |
| `list_policies()` | Your shipping, return, and payment presets | Account API |
| `create_draft(card)` | Uploads photos, creates inventory item and unpublished offer | Media `createImageFromFile`, Inventory `createOrReplaceInventoryItem`, `createOffer` |
| `update_draft(sku, changes)` | Edits a draft after review | Inventory `updateOffer` |
| `publish(offer_ids, confirm)` | Makes drafts live | Inventory `publishOffer` |
| `batch_status(batch_id)` | Reads the manifest: what is staged, drafted, published, failed | Cloud Storage |

---

## 4. Build steps

Each phase ends with a check you can run before moving on.

### Phase 1: Cloud Run skeleton and connector

- Python MCP server on streamable HTTP (Cloud Run does not host stdio servers).
- OAuth in front of it, restricted to your Google account.
- Deploy, then add it as a custom connector in Claude on web or desktop. It then shows up on the phone app.
- One tool only: `setup_check()` returning a stub.

**Done when:** Claude on your phone can call `setup_check()` and a signed-out request is rejected.

### Phase 2: eBay auth and a sandbox test listing

- Token module: exchange refresh token for access token, cache it, refresh on expiry.
- Environment switch: `EBAY_ENV=sandbox|production` picks base URLs and keys.
- `setup_check()` becomes real: verifies policies opt-in and location.
- Hardcoded test: one inventory item, one offer, publish in sandbox.

**Done when:** a sandbox listing ID comes back from `publish`.

### Phase 3: Intake and cropping

- `get_upload_urls` and `pull_drive_inbox`, both writing to `batches/<batch_id>/raw/`.
- Cropping: find the card's four corners on a dark background, perspective-warp to a 2.5 x 3.5 ratio, light auto-levels, no retouching that hides flaws.
- Slab path: keep the whole slab including the label.
- Pairing: front and back by subfolder, or by shooting order (1 front, 2 back, 3 front...).
- Return images downscaled to roughly 1000 px on the long side, and write full-size crops to `batches/<batch_id>/cropped/`.
- Write a manifest: `batches/<batch_id>/manifest.json`.

**Done when:** 20 test photos come back as 10 clean pairs, with any failed crops flagged instead of silently skipped.

### Phase 4: Listing data and draft creation

- Category lookup. Expected leaf categories: CCG Individual Cards (183454) for Pokémon, Sports Trading Card Singles (261328) for sports.
- Requirements lookup, cached per category.
- Condition handling (section 5).
- `create_draft`: upload images to eBay Picture Services, create the inventory item with aspects and condition, create the offer with price, category, quantity, policy IDs, and location.
- SKU scheme so reruns are idempotent, for example `PKM-<set>-<number>-<seq>` and `SPT-<year>-<set>-<number>-<seq>`.

**Done when:** a real card goes from photos to an unpublished sandbox offer with every required item specific filled.

### Phase 5: Pricing and shipping rules

- Pokémon: tcgcsv market price as the anchor, cross-checked against active eBay listings.
- Sports: active eBay comps only (lower confidence, always flagged for review).
- Shipping policy chosen by rule (section 6).
- `find_comps` returns the comps themselves, not just a number.

**Done when:** every draft carries a price, the evidence for it, and a confidence flag.

### Phase 6: Batch review, publish, logging

- Review table per batch: photo, title, condition, price, comps, shipping, flags.
- `update_draft` for edits, `publish` for approved rows only.
- Manifest records status per card and the eBay listing ID.
- Feeder A also moves local photos into `listed/` and appends to a local CSV.

**Done when:** a 25-card batch can be staged, reviewed, partly edited, and published in one sitting, and rerunning the batch creates no duplicates.

### Phase 7: Production cutover

- Production keyset (eBay requires handling the marketplace account deletion notification requirement before production keys are enabled).
- Repeat consent against production, store the new refresh token.
- Flip `EBAY_ENV`, list three low-value cards, confirm they look right on the site.

---

## 5. Card-specific rules

**Condition.** Card singles must be listed as Graded or Ungraded with condition descriptors.

- Graded: professional grader and grade, cert number recommended.
- Ungraded: card condition (Near Mint or Better, Excellent, Very Good, Poor).
- Descriptor names and values are passed as numeric IDs. Pull them from `getItemConditionPolicies` and cache them. Do not hardcode.
- Claude proposes a condition from the photos, but you confirm it. Photos hide surface wear.

**Identification fields Claude extracts.**

- Pokémon: name, set, card number, rarity, finish (holo, reverse, etc.), language.
- Sports: player, year, manufacturer and set, card number, parallel or insert, serial number, rookie or autograph flags.
- Sports parallels are the main misread risk. Anything with a parallel or serial number gets a review flag.

**Title.** 80 characters maximum. Lead with the terms buyers search: year, set, player or Pokémon, card number, parallel, then grade.

**Description.** Short template: what it is, condition statement, "see photos", how it ships. No claims the photos cannot support.

---

## 6. Shipping presets

| Preset | When | Notes |
|---|---|---|
| Standard Envelope | Raw card priced under $20 | Service code `US_eBayStandardEnvelope`. At most two top-loaded cards. No graded cards. Needs an eBay-generated label |
| Ground Advantage | $20 and up, or any graded card | Bubble mailer |
| Ground Advantage, insured | Above a value you choose | Set the threshold yourself |

The tool picks the fulfillment policy ID from price and graded status, and the review table shows which one it picked.

---

## 7. Orchestration workflow (what a run looks like)

### Desktop run (Claude Code in the photo folder)

1. Call `setup_check()`. Stop if anything is missing.
2. Count the new photos, call `get_upload_urls(count)`, upload the raw files.
3. Call `prep_images(batch_id)`. Report any failed crops.
4. Work in chunks of about 10 cards (images are heavy on context). For each card:
   1. Read front and back, extract the identification fields.
   2. `suggest_category`, then `get_listing_requirements`.
   3. `find_comps`, propose a price.
   4. Assemble title, description, item specifics, proposed condition, shipping preset.
5. Show the review table for the whole batch. Wait.
6. Apply edits, then `create_draft` for approved rows.
7. Ask once more before `publish`. Publish only the rows named.
8. Move published photos to `listed/`, append to `listings.csv`, print `batch_status`.

### Phone run (Drive inbox)

Same as above, except step 2 is `pull_drive_inbox()` and step 8 skips the local file moves.

### Guardrails

- Never call `publish` without an approval in the same conversation that names the rows.
- Never fill a required item specific with a guess. Leave it blank and flag it.
- Never reuse a SKU for a different card.
- Anything priced above a threshold you set gets a second look before publishing.
- On any eBay error, record it in the manifest and continue with the next card.

### Folder instructions for Claude Code (drop in as CLAUDE.md)

```markdown
This folder holds card photos to list on eBay through the ebay-lister connector.
- New photos are in the top level. Fronts and backs alternate in filename order.
- Follow the desktop run in the build plan, in order.
- Process 10 cards at a time.
- Show a review table and wait for approval before create_draft.
- Ask again before publish. Publish only the rows I name.
- After publishing, move the photos to listed/ and append to listings.csv.
- Flag any sports card with a parallel or serial number for manual review.
```

---

## 8. Things to verify while building

- Whether listings created through the Inventory API can be edited in Seller Hub, or only through the API. This decides how you fix typos after publishing.
- Which OAuth scope the Media API image upload needs on your keyset.
- The exact condition enum values and descriptor IDs for both card categories, from `getItemConditionPolicies`.
- Sold-comps access: the Marketplace Insights API is limited release. Apply if you want it, but do not build around it.
- Which Standard Envelope card subcategories are supported for your listings.
- How unused eBay Picture Services images expire, so drafts left sitting for weeks do not lose their photos.

---

## 9. References

- [Inventory API: from inventory item to offer](https://developer.ebay.com/api-docs/sell/static/inventory/inventory-item-to-offer.html)
- [Inventory API: required fields for publishing offers](https://developer.ebay.com/api-docs/sell/static/inventory/publishing-offers.html)
- [Media API: createImageFromFile](https://www.developer.ebay.com/api-docs/commerce/media/resources/image/methods/createImageFromFile)
- [Taxonomy API methods](https://developer.ebay.com/api-docs/buy/taxonomy/resources/methods)
- [Metadata API: getItemConditionPolicies](https://developer.ebay.com/api-docs/sell/metadata/resources/marketplace/methods/getItemConditionPolicies)
- [Trading card condition mandates](https://developer.ebay.com/updates/newsletter/q4_2023)
- [Marketplace Insights API overview](https://www.developer.ebay.com/api-docs/buy/marketplace-insights/overview.html)
- [Using the eBay standard envelope service](https://developer.ebay.com/api-docs/sell/static/seller-accounts/using-the-ebay-standard-envelope-service.html)
- [Host MCP servers on Cloud Run](https://docs.cloud.google.com/run/docs/host-mcp-servers)
- [Building custom connectors via remote MCP servers](https://support.claude.com/en/articles/11503834-building-custom-connectors-via-remote-mcp-servers)
