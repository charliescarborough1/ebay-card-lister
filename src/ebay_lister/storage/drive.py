"""Google Drive inbox intake puller."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ebay_lister.config import Settings
from ebay_lister.models import BatchManifest, DrivePullResult
from ebay_lister.storage.gcs import StorageBackend, generate_batch_id, next_raw_index

IMPORTED_IDS_PATH = "drive_inbox/imported_ids.json"
_DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]
_IMAGE_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".heic",
    ".heif",
    ".bmp",
    ".tif",
    ".tiff",
}


def _sanitize_filename(name: str) -> str:
    """Sanitize a Drive filename into a safe single-segment filename."""
    base = Path(name).name.strip()
    if not base:
        return "image.jpg"
    parsed = Path(base)
    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", parsed.stem).strip("._-")
    safe_suffix = re.sub(r"[^A-Za-z0-9.]+", "", parsed.suffix)
    if not safe_stem:
        safe_stem = "image"
    if not safe_suffix:
        safe_suffix = ".jpg"
    return f"{safe_stem}{safe_suffix}"


def _is_image_item(item: dict[str, Any]) -> bool:
    mime_type = str(item.get("mimeType", "")).strip().lower()
    if mime_type:
        return mime_type.startswith("image/")
    name = str(item.get("name", "")).strip()
    suffix = Path(name).suffix.lower()
    return not suffix or suffix in _IMAGE_EXTENSIONS


class DriveInboxPuller:
    """Pulls newly added card photos from a configured Google Drive folder."""

    def __init__(
        self,
        settings: Settings,
        storage: StorageBackend,
        drive_service: Any | None = None,
    ) -> None:
        self._settings = settings
        self._storage = storage
        self._drive_service = drive_service

    def _get_drive_service(self) -> Any:
        if self._drive_service is None:
            import google.auth
            from googleapiclient.discovery import build

            credentials, _ = google.auth.default(scopes=_DRIVE_SCOPES)
            self._drive_service = build(
                "drive",
                "v3",
                credentials=credentials,
                cache_discovery=False,
            )
        return self._drive_service

    def _load_imported_ids(self) -> set[str]:
        if not self._storage.exists(IMPORTED_IDS_PATH):
            return set()
        raw = self._storage.read_bytes(IMPORTED_IDS_PATH).decode("utf-8")
        data = json.loads(raw)
        if isinstance(data, list):
            return {str(item) for item in data}
        if isinstance(data, dict):
            return {str(item) for item in data.get("imported_ids", [])}
        return set()

    def _save_imported_ids(self, imported_ids: set[str]) -> str:
        payload = json.dumps({"imported_ids": sorted(imported_ids)}, indent=2).encode("utf-8")
        return self._storage.write_bytes(
            IMPORTED_IDS_PATH,
            payload,
            content_type="application/json",
        )

    def _list_folder_images(self, service: Any, folder_id: str) -> list[dict[str, Any]]:
        query = (
            f"'{folder_id}' in parents "
            "and mimeType contains 'image/' "
            "and trashed = false"
        )
        items: list[dict[str, Any]] = []
        page_token: str | None = None
        while True:
            response = (
                service.files()
                .list(
                    q=query,
                    fields="nextPageToken, files(id, name, mimeType)",
                    orderBy="name",
                    pageSize=100,
                    pageToken=page_token,
                )
                .execute()
            )
            items.extend(response.get("files", []))
            page_token = response.get("nextPageToken")
            if not page_token:
                break
        return items

    def _download_file(self, service: Any, file_id: str) -> bytes:
        data = service.files().get_media(fileId=file_id).execute()
        if isinstance(data, bytes):
            return data
        if isinstance(data, bytearray):
            return bytes(data)
        if isinstance(data, str):
            return data.encode("utf-8")
        raise TypeError(f"Unexpected response type from Drive get_media: {type(data)!r}")

    def pull_inbox(self, batch_id: str | None = None) -> DrivePullResult:
        """Pull unseen image files from the Drive inbox folder into a staging batch."""
        folder_id = self._settings.drive_inbox_folder_id.strip()
        if not folder_id:
            raise ValueError("drive_inbox_folder_id must be configured to pull Drive inbox")

        service = self._get_drive_service()
        candidates = self._list_folder_images(service, folder_id)
        imported_ids = self._load_imported_ids()

        resolved_batch_id = (
            batch_id.strip() if batch_id and batch_id.strip() else generate_batch_id()
        )
        raw_prefix = f"batches/{resolved_batch_id}/raw/"
        next_index = next_raw_index(self._storage.list_objects(raw_prefix))

        pulled_files: list[str] = []
        skipped_files: list[str] = []
        newly_imported_ids: set[str] = set()

        for item in candidates:
            file_id = str(item.get("id", "")).strip()
            file_name = str(item.get("name", "")).strip() or file_id

            if not _is_image_item(item):
                skipped_files.append(file_name)
                continue

            if not file_id or file_id in imported_ids or file_id in newly_imported_ids:
                skipped_files.append(file_name)
                continue

            content_type = str(item.get("mimeType", "")).strip() or "image/jpeg"
            file_bytes = self._download_file(service, file_id)
            safe_name = _sanitize_filename(file_name)
            object_path = f"{raw_prefix}{next_index:04d}_{safe_name}"

            self._storage.write_bytes(object_path, file_bytes, content_type=content_type)
            pulled_files.append(object_path)
            newly_imported_ids.add(file_id)
            next_index += 1

        if pulled_files:
            imported_ids.update(newly_imported_ids)
            self._save_imported_ids(imported_ids)

            manifest = self._storage.load_manifest(resolved_batch_id)
            if manifest is None:
                manifest = BatchManifest(batch_id=resolved_batch_id, source="drive")
            else:
                manifest.source = "drive"
            self._storage.save_manifest(manifest)

        return DrivePullResult(
            batch_id=resolved_batch_id,
            pulled_count=len(pulled_files),
            files=pulled_files,
            skipped_files=skipped_files,
        )
