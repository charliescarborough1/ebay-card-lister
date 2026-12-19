"""Feeder A local helper CLI for uploading photos, archiving to listed/, and logging CSV."""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
CSV_HEADERS = [
    "published_at",
    "batch_id",
    "card_id",
    "sku",
    "offer_id",
    "listing_id",
    "title",
    "price",
    "shipping_preset",
    "front_photo",
    "back_photo",
]


def discover_new_photos(photo_dir: Path) -> list[Path]:
    """List top-level image files in deterministic filename order."""
    return sorted(
        p
        for p in photo_dir.iterdir()
        if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS
    )


def upload_photos_to_signed_urls(
    photo_paths: list[Path],
    upload_slots: list[dict[str, Any]],
    timeout: float = 60.0,
) -> list[dict[str, str]]:
    """Upload local photos to signed PUT URLs (or file:// URLs in local dev)."""
    if len(photo_paths) > len(upload_slots):
        raise ValueError(
            f"Not enough upload slots ({len(upload_slots)}) for {len(photo_paths)} photos."
        )

    uploaded: list[dict[str, str]] = []
    with httpx.Client(timeout=timeout) as client:
        for photo, slot in zip(photo_paths, upload_slots, strict=False):
            url = slot["upload_url"]
            content_type = slot.get("content_type", "image/jpeg")
            data = photo.read_bytes()
            if url.startswith("file://"):
                dest = Path(url.removeprefix("file://"))
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
            else:
                resp = client.put(url, content=data, headers={"Content-Type": content_type})
                resp.raise_for_status()
            uploaded.append({"local_path": str(photo), "object_path": slot["object_path"]})
    return uploaded


def archive_published_photos(
    photo_dir: Path,
    records: list[dict[str, Any]],
    csv_path: Path | None = None,
) -> dict[str, Any]:
    """Move published photos into photo_dir/listed/ and append rows to listings.csv."""
    listed_dir = photo_dir / "listed"
    listed_dir.mkdir(parents=True, exist_ok=True)
    csv_file = csv_path or (photo_dir / "listings.csv")
    write_header = not csv_file.exists() or csv_file.stat().st_size == 0

    moved_files: list[str] = []
    rows_appended = 0

    with csv_file.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_HEADERS)
        if write_header:
            writer.writeheader()

        for rec in records:
            for key in ("front_photo", "back_photo"):
                filename = rec.get(key)
                if not filename:
                    continue
                src = photo_dir / Path(filename).name
                if src.exists():
                    dest = listed_dir / src.name
                    shutil.move(str(src), str(dest))
                    moved_files.append(str(dest))

            writer.writerow(
                {
                    "published_at": rec.get("published_at") or datetime.now(UTC).isoformat(),
                    "batch_id": rec.get("batch_id", ""),
                    "card_id": rec.get("card_id", ""),
                    "sku": rec.get("sku", ""),
                    "offer_id": rec.get("offer_id", ""),
                    "listing_id": rec.get("listing_id", ""),
                    "title": rec.get("title", ""),
                    "price": rec.get("price", ""),
                    "shipping_preset": rec.get("shipping_preset", ""),
                    "front_photo": rec.get("front_photo", ""),
                    "back_photo": rec.get("back_photo", ""),
                }
            )
            rows_appended += 1

    return {
        "moved_count": len(moved_files),
        "moved_files": moved_files,
        "rows_appended": rows_appended,
        "csv_path": str(csv_file),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ebay-lister-feeder",
        description="Local Feeder A helper for uploading photos and archiving published listings.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    scan_p = sub.add_parser("scan", help="List top-level photos ready to upload.")
    scan_p.add_argument("photo_dir", type=Path)

    up_p = sub.add_parser("upload", help="Upload top-level photos using a slots JSON file.")
    up_p.add_argument("photo_dir", type=Path)
    up_p.add_argument("slots_json", type=Path)

    arch_p = sub.add_parser(
        "archive",
        help="Move published photos into listed/ and append records to listings.csv.",
    )
    arch_p.add_argument("photo_dir", type=Path)
    arch_p.add_argument("records_json", type=Path)

    args = parser.parse_args(argv)
    if args.command == "scan":
        photos = discover_new_photos(args.photo_dir)
        print(json.dumps({"count": len(photos), "files": [p.name for p in photos]}, indent=2))
        return 0
    if args.command == "upload":
        photos = discover_new_photos(args.photo_dir)
        slots_data = json.loads(args.slots_json.read_text(encoding="utf-8"))
        slots = slots_data.get("slots", slots_data)
        result = upload_photos_to_signed_urls(photos, slots)
        print(json.dumps({"uploaded": result}, indent=2))
        return 0
    if args.command == "archive":
        records = json.loads(args.records_json.read_text(encoding="utf-8"))
        result = archive_published_photos(args.photo_dir, records)
        print(json.dumps(result, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
