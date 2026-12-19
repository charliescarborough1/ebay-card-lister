"""Tests for storage backends, batch manifests, upload slots, and Drive inbox pulling."""

from __future__ import annotations

import json
import re
import time
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from google.api_core.exceptions import NotFound

from ebay_lister.config import Settings
from ebay_lister.models import BatchManifest, CardStatus, ManifestCard
from ebay_lister.storage import (
    DriveInboxPuller,
    GCSStorageBackend,
    LocalStorageBackend,
    StorageBackend,
    create_storage_backend,
)
from ebay_lister.storage.drive import IMPORTED_IDS_PATH


class FakeDriveService:
    """In-memory fake matching the googleapiclient Drive v3 chained interface."""

    def __init__(
        self,
        pages: list[dict[str, Any]],
        contents: dict[str, bytes] | None = None,
    ) -> None:
        self._pages = pages
        self._contents = contents or {}
        self.list_calls: list[dict[str, Any]] = []
        self.download_calls: list[str] = []

    def files(self) -> FakeDriveService:
        return self

    def list(self, **kwargs: Any) -> _FakeRequest:
        self.list_calls.append(kwargs)
        page_token = kwargs.get("pageToken")
        page_idx = int(page_token) if page_token is not None else 0
        payload = self._pages[page_idx] if page_idx < len(self._pages) else {"files": []}
        return _FakeRequest(payload)

    def get_media(self, fileId: str) -> _FakeRequest:
        self.download_calls.append(fileId)
        return _FakeRequest(self._contents[fileId])


class _FakeRequest:
    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def execute(self) -> Any:
        return self._payload


def test_package_exports_and_factory(tmp_path: Path) -> None:
    local_settings = Settings(
        storage_backend="local",
        local_storage_dir=tmp_path / "store",
    )
    local_backend = create_storage_backend(local_settings)
    assert isinstance(local_backend, StorageBackend)
    assert isinstance(local_backend, LocalStorageBackend)
    assert local_backend.root_dir == (tmp_path / "store").resolve()

    gcs_settings = Settings(
        storage_backend="gcs",
        gcs_bucket_name="card-lister-bucket",
        gcp_project_id="test-project",
    )
    gcs_backend = create_storage_backend(gcs_settings)
    assert isinstance(gcs_backend, GCSStorageBackend)
    assert gcs_backend.bucket_name == "card-lister-bucket"

    with pytest.raises(ValueError, match="gcs_bucket_name"):
        create_storage_backend(Settings(storage_backend="gcs", gcs_bucket_name=""))


def test_local_storage_backend_crud_and_urls(tmp_path: Path) -> None:
    backend = LocalStorageBackend(root_dir=tmp_path / "local")
    assert backend.bucket_name == "local"

    ok, msg = backend.health_check()
    assert ok is True
    assert "ready" in msg.lower()

    assert not backend.exists("batches/b1/raw/img_0001.jpg")
    with pytest.raises(FileNotFoundError):
        backend.read_bytes("batches/b1/raw/img_0001.jpg")

    written_path = backend.write_bytes(
        "/batches/b1/raw/img_0001.jpg",
        b"jpeg-data",
        content_type="image/jpeg",
    )
    assert written_path == "batches/b1/raw/img_0001.jpg"
    assert backend.exists("batches/b1/raw/img_0001.jpg")
    assert backend.read_bytes("batches/b1/raw/img_0001.jpg") == b"jpeg-data"

    backend.write_bytes("batches/b1/raw/img_0002.jpg", b"jpeg-2")
    backend.write_bytes("batches/b2/raw/img_0001.jpg", b"other-batch")
    assert backend.list_objects("batches/b1/raw/") == [
        "batches/b1/raw/img_0001.jpg",
        "batches/b1/raw/img_0002.jpg",
    ]

    upload_url = backend.generate_upload_url("batches/b1/raw/img_0003.jpg")
    assert upload_url.startswith("file://")
    assert upload_url.endswith("/batches/b1/raw/img_0003.jpg")
    assert (tmp_path / "local" / "batches" / "b1" / "raw").is_dir()
    assert not backend.exists("batches/b1/raw/img_0003.jpg")

    with pytest.raises(ValueError, match="outside storage root"):
        backend.read_bytes("../escape.txt")


def test_gcs_storage_backend_with_mock_client() -> None:
    mock_client = MagicMock()
    mock_bucket = MagicMock()
    mock_blob = MagicMock()
    mock_client.bucket.return_value = mock_bucket
    mock_bucket.blob.return_value = mock_blob
    mock_blob.generate_signed_url.return_value = "https://storage.googleapis.com/signed-put"
    mock_blob.download_as_bytes.return_value = b"hello"
    mock_blob.exists.return_value = True
    mock_bucket.exists.return_value = True

    listed_blob_a = MagicMock()
    listed_blob_a.name = "batches/b1/raw/img_0002.jpg"
    listed_blob_b = MagicMock()
    listed_blob_b.name = "batches/b1/raw/img_0001.jpg"
    mock_client.list_blobs.return_value = [listed_blob_a, listed_blob_b]

    backend = GCSStorageBackend(bucket_name="my-bucket", client=mock_client)

    url = backend.generate_upload_url(
        "batches/b1/raw/img_0001.jpg",
        content_type="image/jpeg",
        expires_minutes=20,
    )
    assert url == "https://storage.googleapis.com/signed-put"
    mock_blob.generate_signed_url.assert_called_once_with(
        version="v4",
        expiration=timedelta(minutes=20),
        method="PUT",
        content_type="image/jpeg",
    )

    assert backend.write_bytes("batches/b1/raw/img_0001.jpg", b"abc", "image/jpeg") == (
        "batches/b1/raw/img_0001.jpg"
    )
    mock_blob.upload_from_string.assert_called_once_with(b"abc", content_type="image/jpeg")

    assert backend.read_bytes("batches/b1/raw/img_0001.jpg") == b"hello"
    assert backend.exists("batches/b1/raw/img_0001.jpg") is True
    assert backend.list_objects("batches/b1/raw/") == [
        "batches/b1/raw/img_0001.jpg",
        "batches/b1/raw/img_0002.jpg",
    ]
    assert backend.health_check() == (True, "GCS bucket 'my-bucket' is reachable")

    mock_blob.download_as_bytes.side_effect = NotFound("missing")
    with pytest.raises(FileNotFoundError):
        backend.read_bytes("batches/b1/raw/missing.jpg")


def test_manifest_load_and_save(tmp_path: Path) -> None:
    backend = LocalStorageBackend(root_dir=tmp_path)
    batch_id = "batch-20261205-010203-abcdef"

    assert backend.manifest_path(batch_id) == f"batches/{batch_id}/manifest.json"
    assert backend.load_manifest(batch_id) is None

    manifest = BatchManifest(
        batch_id=batch_id,
        source="upload",
        cards=[
            ManifestCard(
                card_id="card-001",
                pair_index=1,
                raw_front=f"batches/{batch_id}/raw/img_0001.jpg",
                status=CardStatus.STAGED,
            )
        ],
    )
    original_updated_at = manifest.updated_at
    time.sleep(0.01)

    saved_path = backend.save_manifest(manifest)
    assert saved_path == f"batches/{batch_id}/manifest.json"
    assert manifest.updated_at != original_updated_at

    loaded = backend.load_manifest(batch_id)
    assert loaded is not None
    assert loaded.batch_id == batch_id
    assert len(loaded.cards) == 1
    assert loaded.cards[0].card_id == "card-001"


def test_create_upload_slots_new_and_existing_batch(tmp_path: Path) -> None:
    backend = LocalStorageBackend(root_dir=tmp_path)

    result = backend.create_upload_slots(count=3, expires_minutes=10)
    assert re.match(r"^batch-\d{8}-\d{6}-[0-9a-f]{6}$", result.batch_id)
    assert result.bucket == "local"
    assert [slot.index for slot in result.slots] == [1, 2, 3]
    assert [slot.object_path for slot in result.slots] == [
        f"batches/{result.batch_id}/raw/img_0001.jpg",
        f"batches/{result.batch_id}/raw/img_0002.jpg",
        f"batches/{result.batch_id}/raw/img_0003.jpg",
    ]
    assert all(slot.upload_url.startswith("file://") for slot in result.slots)
    assert all(slot.expires_in_seconds == 600 for slot in result.slots)

    manifest = backend.load_manifest(result.batch_id)
    assert manifest is not None
    assert manifest.source == "upload"

    # Simulate uploading the first two files and adding card state to the manifest
    backend.write_bytes(result.slots[0].object_path, b"front-1")
    backend.write_bytes(result.slots[1].object_path, b"back-1")
    manifest.cards.append(
        ManifestCard(
            card_id="card-001",
            pair_index=1,
            raw_front=result.slots[0].object_path,
            raw_back=result.slots[1].object_path,
        )
    )
    backend.save_manifest(manifest)

    # Calling create_upload_slots for the existing batch continues numbering & preserves manifest
    more = backend.create_upload_slots(
        count=2,
        batch_id=result.batch_id,
        content_type="image/png",
    )
    assert more.batch_id == result.batch_id
    assert [slot.index for slot in more.slots] == [3, 4]
    assert [slot.object_path for slot in more.slots] == [
        f"batches/{result.batch_id}/raw/img_0003.png",
        f"batches/{result.batch_id}/raw/img_0004.png",
    ]

    reloaded_manifest = backend.load_manifest(result.batch_id)
    assert reloaded_manifest is not None
    assert len(reloaded_manifest.cards) == 1
    assert reloaded_manifest.cards[0].card_id == "card-001"

    with pytest.raises(ValueError, match="count"):
        backend.create_upload_slots(count=0)


def test_drive_inbox_puller_requires_folder_id(tmp_path: Path) -> None:
    storage = LocalStorageBackend(root_dir=tmp_path)
    settings = Settings(storage_backend="local", drive_inbox_folder_id="")
    puller = DriveInboxPuller(
        settings=settings,
        storage=storage,
        drive_service=FakeDriveService([]),
    )

    with pytest.raises(ValueError, match="drive_inbox_folder_id"):
        puller.pull_inbox()


def test_drive_inbox_puller_new_pull_and_dedup_rerun(tmp_path: Path) -> None:
    storage = LocalStorageBackend(root_dir=tmp_path)
    settings = Settings(
        storage_backend="local",
        local_storage_dir=tmp_path,
        drive_inbox_folder_id="folder-123",
    )
    drive_service = FakeDriveService(
        pages=[
            {
                "files": [
                    {"id": "drv-1", "name": "Charizard Front (1).jpg", "mimeType": "image/jpeg"},
                    {"id": "drv-2", "name": "Charizard Back.png", "mimeType": "image/png"},
                ],
                "nextPageToken": "1",
            },
            {
                "files": [
                    {"id": "drv-3", "name": "Pikachu Front.jpg", "mimeType": "image/jpeg"},
                ],
            },
        ],
        contents={
            "drv-1": b"img-bytes-1",
            "drv-2": b"img-bytes-2",
            "drv-3": b"img-bytes-3",
        },
    )

    puller = DriveInboxPuller(settings=settings, storage=storage, drive_service=drive_service)
    first_result = puller.pull_inbox()

    assert re.match(r"^batch-\d{8}-\d{6}-[0-9a-f]{6}$", first_result.batch_id)
    assert first_result.pulled_count == 3
    assert first_result.skipped_files == []
    assert first_result.files == [
        f"batches/{first_result.batch_id}/raw/0001_Charizard_Front_1.jpg",
        f"batches/{first_result.batch_id}/raw/0002_Charizard_Back.png",
        f"batches/{first_result.batch_id}/raw/0003_Pikachu_Front.jpg",
    ]
    assert storage.read_bytes(first_result.files[0]) == b"img-bytes-1"
    assert storage.read_bytes(first_result.files[1]) == b"img-bytes-2"
    assert storage.read_bytes(first_result.files[2]) == b"img-bytes-3"

    # Verify Drive query filtered for non-trashed images in the configured folder
    assert "'folder-123' in parents" in drive_service.list_calls[0]["q"]
    assert "mimeType contains 'image/'" in drive_service.list_calls[0]["q"]
    assert "trashed = false" in drive_service.list_calls[0]["q"]

    # Verify imported IDs persisted
    imported_payload = json.loads(storage.read_bytes(IMPORTED_IDS_PATH).decode("utf-8"))
    assert imported_payload["imported_ids"] == ["drv-1", "drv-2", "drv-3"]

    # Verify manifest saved with source="drive"
    manifest = storage.load_manifest(first_result.batch_id)
    assert manifest is not None
    assert manifest.source == "drive"

    # Rerun without new files: nothing should be re-pulled
    drive_service.download_calls.clear()
    second_result = puller.pull_inbox()
    assert second_result.pulled_count == 0
    assert second_result.files == []
    assert second_result.skipped_files == [
        "Charizard Front (1).jpg",
        "Charizard Back.png",
        "Pikachu Front.jpg",
    ]
    assert drive_service.download_calls == []

    # Add a 4th image to Drive and pull into an explicit existing batch_id
    drive_service._pages = [
        {
            "files": [
                {"id": "drv-1", "name": "Charizard Front (1).jpg", "mimeType": "image/jpeg"},
                {"id": "drv-4", "name": "Pikachu Back.jpg", "mimeType": "image/jpeg"},
            ]
        }
    ]
    drive_service._contents["drv-4"] = b"img-bytes-4"

    third_result = puller.pull_inbox(batch_id=first_result.batch_id)
    assert third_result.batch_id == first_result.batch_id
    assert third_result.pulled_count == 1
    assert third_result.files == [
        f"batches/{first_result.batch_id}/raw/0004_Pikachu_Back.jpg",
    ]
    assert third_result.skipped_files == ["Charizard Front (1).jpg"]
    assert storage.read_bytes(third_result.files[0]) == b"img-bytes-4"


def test_drive_inbox_puller_skips_non_images_and_handles_empty_folder(tmp_path: Path) -> None:
    storage = LocalStorageBackend(root_dir=tmp_path)
    settings = Settings(
        storage_backend="local",
        local_storage_dir=tmp_path,
        drive_inbox_folder_id="empty-or-mixed-folder",
    )

    # Empty folder
    empty_service = FakeDriveService(pages=[{"files": []}])
    empty_puller = DriveInboxPuller(settings=settings, storage=storage, drive_service=empty_service)
    empty_result = empty_puller.pull_inbox()
    assert empty_result.pulled_count == 0
    assert empty_result.files == []
    assert empty_result.skipped_files == []
    assert not storage.exists(IMPORTED_IDS_PATH)

    # Folder containing only non-image files (e.g. if API returned them unexpectedly)
    non_image_service = FakeDriveService(
        pages=[
            {
                "files": [
                    {"id": "doc-1", "name": "notes.txt", "mimeType": "text/plain"},
                    {"id": "pdf-1", "name": "invoice.pdf", "mimeType": "application/pdf"},
                ]
            }
        ]
    )
    mixed_puller = DriveInboxPuller(
        settings=settings,
        storage=storage,
        drive_service=non_image_service,
    )
    mixed_result = mixed_puller.pull_inbox()
    assert mixed_result.pulled_count == 0
    assert mixed_result.files == []
    assert mixed_result.skipped_files == ["notes.txt", "invoice.pdf"]
    assert non_image_service.download_calls == []
    assert not storage.exists(IMPORTED_IDS_PATH)
