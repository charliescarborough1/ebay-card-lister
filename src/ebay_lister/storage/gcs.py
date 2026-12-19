"""Storage backend abstraction with GCS and local filesystem implementations."""

from __future__ import annotations

import re
import uuid
from abc import ABC, abstractmethod
from datetime import UTC, datetime, timedelta
from pathlib import Path

from google.api_core.exceptions import NotFound
from google.cloud import storage

from ebay_lister.config import Settings
from ebay_lister.models import BatchManifest, UploadSlot, UploadUrlsResult

_CONTENT_TYPE_EXTENSIONS: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/heic": ".heic",
    "image/heif": ".heif",
}


def generate_batch_id() -> str:
    """Generate a unique timestamped batch identifier."""
    timestamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    suffix = uuid.uuid4().hex[:6]
    return f"batch-{timestamp}-{suffix}"


def _extension_for_content_type(content_type: str) -> str:
    normalized = content_type.split(";", 1)[0].strip().lower()
    return _CONTENT_TYPE_EXTENSIONS.get(normalized, ".jpg")


def next_raw_index(existing_objects: list[str]) -> int:
    """Compute the next 1-based raw image index without colliding with existing files."""
    max_index = 0
    for obj in existing_objects:
        filename = obj.rsplit("/", 1)[-1]
        match = re.match(r"^(?:img_)?(\d+)", filename)
        if match:
            max_index = max(max_index, int(match.group(1)))
    return max(len(existing_objects), max_index) + 1


class StorageBackend(ABC):
    """Abstract storage backend for batch images, manifests, and state files."""

    @property
    @abstractmethod
    def bucket_name(self) -> str:
        """Return the logical bucket or storage root identifier."""

    @abstractmethod
    def generate_upload_url(
        self,
        object_path: str,
        content_type: str = "image/jpeg",
        expires_minutes: int = 15,
    ) -> str:
        """Return a short-lived upload URL for the given object path."""

    @abstractmethod
    def read_bytes(self, object_path: str) -> bytes:
        """Read raw bytes from the given object path."""

    @abstractmethod
    def write_bytes(
        self,
        object_path: str,
        data: bytes,
        content_type: str = "application/octet-stream",
    ) -> str:
        """Write raw bytes to the given object path and return the stored path."""

    @abstractmethod
    def list_objects(self, prefix: str) -> list[str]:
        """List stored object paths matching the given prefix."""

    @abstractmethod
    def exists(self, object_path: str) -> bool:
        """Return True if an object exists at the given path."""

    @abstractmethod
    def health_check(self) -> tuple[bool, str]:
        """Verify storage backend connectivity/readiness."""

    def manifest_path(self, batch_id: str) -> str:
        """Return the canonical manifest path for a batch."""
        return f"batches/{batch_id}/manifest.json"

    def load_manifest(self, batch_id: str) -> BatchManifest | None:
        """Load a batch manifest if it exists, otherwise return None."""
        path = self.manifest_path(batch_id)
        if not self.exists(path):
            return None
        raw = self.read_bytes(path)
        return BatchManifest.model_validate_json(raw.decode("utf-8"))

    def save_manifest(self, manifest: BatchManifest) -> str:
        """Update the manifest timestamp and persist it as JSON."""
        manifest.touch()
        payload = manifest.model_dump_json(indent=2).encode("utf-8")
        return self.write_bytes(
            self.manifest_path(manifest.batch_id),
            payload,
            content_type="application/json",
        )

    def create_upload_slots(
        self,
        count: int,
        batch_id: str | None = None,
        content_type: str = "image/jpeg",
        expires_minutes: int = 15,
    ) -> UploadUrlsResult:
        """Allocate raw upload slots and initialize or update the batch manifest."""
        if count < 1:
            raise ValueError("count must be at least 1")
        if expires_minutes < 1:
            raise ValueError("expires_minutes must be at least 1")

        resolved_batch_id = (
            batch_id.strip() if batch_id and batch_id.strip() else generate_batch_id()
        )
        raw_prefix = f"batches/{resolved_batch_id}/raw/"
        existing_raw = self.list_objects(raw_prefix)
        start_index = next_raw_index(existing_raw)
        extension = _extension_for_content_type(content_type)

        manifest = self.load_manifest(resolved_batch_id)
        if manifest is None:
            manifest = BatchManifest(batch_id=resolved_batch_id, source="upload")
        self.save_manifest(manifest)

        expires_in_seconds = expires_minutes * 60
        slots: list[UploadSlot] = []
        for offset in range(count):
            idx = start_index + offset
            object_path = f"{raw_prefix}img_{idx:04d}{extension}"
            upload_url = self.generate_upload_url(
                object_path=object_path,
                content_type=content_type,
                expires_minutes=expires_minutes,
            )
            slots.append(
                UploadSlot(
                    index=idx,
                    object_path=object_path,
                    upload_url=upload_url,
                    content_type=content_type,
                    expires_in_seconds=expires_in_seconds,
                )
            )

        return UploadUrlsResult(
            batch_id=resolved_batch_id,
            bucket=self.bucket_name,
            slots=slots,
        )


class GCSStorageBackend(StorageBackend):
    """Google Cloud Storage implementation of StorageBackend."""

    def __init__(
        self,
        bucket_name: str,
        project_id: str = "",
        client: storage.Client | None = None,
    ) -> None:
        if not bucket_name:
            raise ValueError("gcs_bucket_name must be provided for GCSStorageBackend")
        self._bucket_name = bucket_name
        self._project_id = project_id
        self._client = client

    @property
    def bucket_name(self) -> str:
        return self._bucket_name

    @property
    def client(self) -> storage.Client:
        if self._client is None:
            self._client = storage.Client(project=self._project_id or None)
        return self._client

    @staticmethod
    def _normalize_path(object_path: str) -> str:
        return object_path.lstrip("/")

    def generate_upload_url(
        self,
        object_path: str,
        content_type: str = "image/jpeg",
        expires_minutes: int = 15,
    ) -> str:
        blob = self.client.bucket(self._bucket_name).blob(self._normalize_path(object_path))
        kwargs: dict[str, object] = {
            "version": "v4",
            "expiration": timedelta(minutes=expires_minutes),
            "method": "PUT",
            "content_type": content_type,
        }
        # On Cloud Run, ADC credentials lack a local private key; pass service_account_email
        # and a fresh access_token so google-cloud-storage signs via IAM SignBlob.
        creds = getattr(self.client, "_credentials", None)
        if creds is not None and not hasattr(creds, "sign_bytes"):
            sa_email = getattr(creds, "service_account_email", None)
            if sa_email:
                if not getattr(creds, "valid", False) or not getattr(creds, "token", None):
                    from google.auth.transport.requests import Request as GoogleAuthRequest

                    creds.refresh(GoogleAuthRequest())
                kwargs["service_account_email"] = sa_email
                kwargs["access_token"] = creds.token
        return blob.generate_signed_url(**kwargs)

    def read_bytes(self, object_path: str) -> bytes:
        norm = self._normalize_path(object_path)
        blob = self.client.bucket(self._bucket_name).blob(norm)
        try:
            return blob.download_as_bytes()
        except NotFound as exc:
            raise FileNotFoundError(norm) from exc

    def write_bytes(
        self,
        object_path: str,
        data: bytes,
        content_type: str = "application/octet-stream",
    ) -> str:
        norm = self._normalize_path(object_path)
        blob = self.client.bucket(self._bucket_name).blob(norm)
        blob.upload_from_string(data, content_type=content_type)
        return norm

    def list_objects(self, prefix: str) -> list[str]:
        norm_prefix = self._normalize_path(prefix)
        blobs = self.client.list_blobs(self._bucket_name, prefix=norm_prefix)
        return sorted(blob.name for blob in blobs)

    def exists(self, object_path: str) -> bool:
        blob = self.client.bucket(self._bucket_name).blob(self._normalize_path(object_path))
        return bool(blob.exists())

    def health_check(self) -> tuple[bool, str]:
        try:
            bucket = self.client.bucket(self._bucket_name)
            if bucket.exists():
                return True, f"GCS bucket '{self._bucket_name}' is reachable"
            return False, f"GCS bucket '{self._bucket_name}' was not found"
        except Exception as exc:
            return False, f"GCS health check failed: {exc}"


class LocalStorageBackend(StorageBackend):
    """Local filesystem storage backend mirroring GCS semantics for dev and tests."""

    def __init__(
        self,
        root_dir: str | Path = Path("./local_storage"),
        bucket_name: str = "local",
    ) -> None:
        self._root_dir = Path(root_dir).resolve()
        self._root_dir.mkdir(parents=True, exist_ok=True)
        self._bucket_name = bucket_name

    @property
    def root_dir(self) -> Path:
        return self._root_dir

    @property
    def bucket_name(self) -> str:
        return self._bucket_name

    def _normalize_path(self, object_path: str) -> str:
        return object_path.lstrip("/")

    def _resolve_path(self, object_path: str) -> Path:
        clean = self._normalize_path(object_path)
        target = (self._root_dir / clean).resolve()
        if target != self._root_dir and self._root_dir not in target.parents:
            raise ValueError(f"Invalid object path outside storage root: {object_path!r}")
        return target

    def generate_upload_url(
        self,
        object_path: str,
        content_type: str = "image/jpeg",
        expires_minutes: int = 15,
    ) -> str:
        target = self._resolve_path(object_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        return target.as_uri()

    def read_bytes(self, object_path: str) -> bytes:
        target = self._resolve_path(object_path)
        if not target.is_file():
            raise FileNotFoundError(object_path)
        return target.read_bytes()

    def write_bytes(
        self,
        object_path: str,
        data: bytes,
        content_type: str = "application/octet-stream",
    ) -> str:
        norm = self._normalize_path(object_path)
        target = self._resolve_path(norm)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return norm

    def list_objects(self, prefix: str) -> list[str]:
        norm_prefix = self._normalize_path(prefix)
        results: list[str] = []
        for path in self._root_dir.rglob("*"):
            if path.is_file():
                rel = path.relative_to(self._root_dir).as_posix()
                if rel.startswith(norm_prefix):
                    results.append(rel)
        return sorted(results)

    def exists(self, object_path: str) -> bool:
        target = self._resolve_path(object_path)
        return target.is_file()

    def health_check(self) -> tuple[bool, str]:
        try:
            self._root_dir.mkdir(parents=True, exist_ok=True)
            if self._root_dir.is_dir():
                return True, f"Local storage directory '{self._root_dir}' is ready"
            return False, f"Local storage path '{self._root_dir}' is not a directory"
        except OSError as exc:
            return False, f"Local storage health check failed: {exc}"


def create_storage_backend(settings: Settings) -> StorageBackend:
    """Instantiate the configured storage backend from Settings."""
    if settings.storage_backend == "local":
        return LocalStorageBackend(root_dir=settings.local_storage_dir)
    if settings.storage_backend == "gcs":
        return GCSStorageBackend(
            bucket_name=settings.gcs_bucket_name,
            project_id=settings.gcp_project_id,
        )
    raise ValueError(f"Unsupported storage backend: {settings.storage_backend!r}")
