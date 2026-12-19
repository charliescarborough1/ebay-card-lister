"""Tests for OpenCV card/slab cropping, pairing, downscaling, and batch prep."""

from __future__ import annotations

import io
from pathlib import PurePosixPath

import cv2
import numpy as np
from PIL import Image

from ebay_lister.imaging import (
    CardCropper,
    CropResult,
    downscale_image_bytes,
    pair_raw_images,
    prep_batch_images,
)
from ebay_lister.models import BatchManifest, CardStatus


class InMemoryStorage:
    """Simple in-memory storage backend matching the expected storage interface."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    def list_files(self, prefix: str) -> list[str]:
        return sorted(k for k in self.files if k.startswith(prefix))

    def read_bytes(self, path: str) -> bytes:
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]

    def write_bytes(
        self,
        path: str,
        data: bytes,
        content_type: str = "application/octet-stream",
    ) -> None:
        self.files[path] = data

    def exists(self, path: str) -> bool:
        return path in self.files


def _encode_jpg(img: np.ndarray, quality: int = 95) -> bytes:
    ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
    assert ok
    return buf.tobytes()


def _decode_jpg(data: bytes) -> np.ndarray:
    arr = np.frombuffer(data, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    assert img is not None
    return img


def _rotate_and_paste(
    canvas: np.ndarray,
    patch: np.ndarray,
    angle_deg: float,
) -> np.ndarray:
    """Paste `patch` centered onto `canvas` rotated by `angle_deg`."""
    ch, cw = canvas.shape[:2]
    ph, pw = patch.shape[:2]

    # Place patch in center of a temporary canvas of size (ch, cw)
    tmp = np.zeros_like(canvas)
    mask = np.zeros((ch, cw), dtype=np.uint8)

    y0 = (ch - ph) // 2
    x0 = (cw - pw) // 2
    tmp[y0 : y0 + ph, x0 : x0 + pw] = patch
    mask[y0 : y0 + ph, x0 : x0 + pw] = 255

    center = (cw / 2.0, ch / 2.0)
    rot_mat = cv2.getRotationMatrix2D(center, angle_deg, 1.0)
    rotated_tmp = cv2.warpAffine(tmp, rot_mat, (cw, ch), flags=cv2.INTER_LINEAR)
    rotated_mask = cv2.warpAffine(mask, rot_mat, (cw, ch), flags=cv2.INTER_NEAREST)

    out = canvas.copy()
    fg = rotated_mask > 0
    out[fg] = rotated_tmp[fg]
    return out


def _make_synthetic_raw_card_scene(
    angle_deg: float = 12.0,
    canvas_size: tuple[int, int] = (1800, 1400),
    card_size: tuple[int, int] = (1050, 750),
    seed: int = 42,
) -> bytes:
    """Synthesize a 2.5x3.5 trading card tilted on a dark textured background."""
    rng = np.random.default_rng(seed)
    ch, cw = canvas_size
    ph, pw = card_size  # 750 x 1050 -> 2.5 : 3.5

    # Dark mat background with subtle noise
    bg = rng.integers(14, 30, size=(ch, cw, 3), dtype=np.uint8)

    # Card base: light cream/white border
    card = np.full((ph, pw, 3), (232, 236, 240), dtype=np.uint8)
    # Inner colored frame
    cv2.rectangle(card, (35, 35), (pw - 35, ph - 35), (45, 110, 195), -1)
    # Title bar
    cv2.rectangle(card, (60, 55), (pw - 60, 130), (240, 225, 175), -1)
    # Artwork window
    cv2.rectangle(card, (65, 150), (pw - 65, 560), (210, 140, 60), -1)
    cv2.circle(card, (pw // 2, 355), 115, (70, 50, 180), -1)
    # Text / stats box
    cv2.rectangle(card, (65, 595), (pw - 65, ph - 70), (235, 235, 225), -1)
    cv2.line(card, (90, 670), (pw - 90, 670), (40, 40, 40), 6)
    cv2.line(card, (90, 740), (pw - 140, 740), (60, 60, 60), 6)

    scene = _rotate_and_paste(bg, card, angle_deg)
    return _encode_jpg(scene)


def _make_synthetic_slab_scene(
    angle_deg: float = 4.0,
    canvas_size: tuple[int, int] = (2000, 1400),
    slab_size: tuple[int, int] = (1284, 756),  # 756 / 1284 ≈ 0.5888 (3.15 x 5.35 ratio)
    seed: int = 7,
) -> bytes:
    """Synthesize a graded slab (~0.59 aspect ratio) with top label band on a dark background."""
    rng = np.random.default_rng(seed)
    ch, cw = canvas_size
    sh, sw = slab_size

    bg = rng.integers(15, 28, size=(ch, cw, 3), dtype=np.uint8)

    # Translucent/light-silver outer slab casing
    slab = np.full((sh, sw, 3), (185, 192, 200), dtype=np.uint8)
    cv2.rectangle(slab, (0, 0), (sw - 1, sh - 1), (225, 230, 235), 12)

    # Top PSA-style label band (distinct bright white + red border)
    cv2.rectangle(slab, (48, 42), (sw - 48, 250), (245, 245, 250), -1)
    cv2.rectangle(slab, (48, 42), (sw - 48, 250), (40, 40, 210), 10)  # Red in BGR
    cv2.line(slab, (80, 115), (sw - 80, 115), (30, 30, 30), 8)
    cv2.line(slab, (80, 175), (sw - 180, 175), (30, 30, 30), 6)

    # Dark inner well surrounding the encased card
    cv2.rectangle(slab, (48, 285), (sw - 48, sh - 45), (55, 60, 68), -1)

    # Encased inner card
    cv2.rectangle(slab, (90, 325), (sw - 90, sh - 80), (235, 235, 230), -1)
    cv2.rectangle(slab, (125, 360), (sw - 125, sh - 115), (60, 130, 80), -1)
    cv2.circle(slab, (sw // 2, 680), 120, (220, 180, 60), -1)

    scene = _rotate_and_paste(bg, slab, angle_deg)
    return _encode_jpg(scene)


def test_raw_card_tilted_12_degrees_crops_to_25_35() -> None:
    cropper = CardCropper()
    raw_bytes = _make_synthetic_raw_card_scene(angle_deg=12.0)

    result = cropper.crop_card(raw_bytes)
    assert isinstance(result, CropResult)
    assert not result.crop_failed
    assert not result.is_slab
    assert result.warnings == []
    assert result.cropped_bytes is not None

    cropped = _decode_jpg(result.cropped_bytes)
    ch, cw = cropped.shape[:2]
    assert cw == 1000
    assert ch == 1400
    aspect = cw / ch
    assert abs(aspect - (2.5 / 3.5)) < 0.01

    preview = _decode_jpg(result.preview_bytes)
    ph, pw = preview.shape[:2]
    assert max(ph, pw) <= 1000
    assert ph == 1000
    assert abs((pw / ph) - (2.5 / 3.5)) < 0.01


def test_graded_slab_detected_and_preserves_top_label() -> None:
    cropper = CardCropper()
    slab_bytes = _make_synthetic_slab_scene(angle_deg=5.0)

    result = cropper.crop_card(slab_bytes)
    assert not result.crop_failed
    assert result.is_slab
    assert result.cropped_bytes is not None

    cropped = _decode_jpg(result.cropped_bytes)
    sh, sw = cropped.shape[:2]
    aspect = sw / sh
    assert aspect <= 0.655
    assert abs(aspect - 0.59) < 0.03

    # Verify the top label band (upper 20% of slab) was preserved and is bright (not cropped off)
    top_band = cropped[int(sh * 0.05) : int(sh * 0.18), int(sw * 0.15) : int(sw * 0.85)]
    assert float(top_band.mean()) > 160.0

    preview = _decode_jpg(result.preview_bytes)
    assert max(preview.shape[:2]) <= 1000


def test_blank_noisy_dark_image_fails_gracefully_with_preview() -> None:
    cropper = CardCropper()
    rng = np.random.default_rng(99)
    noisy_dark = rng.integers(8, 38, size=(1500, 1200, 3), dtype=np.uint8)
    raw_bytes = _encode_jpg(noisy_dark)

    result = cropper.crop_card(raw_bytes)
    assert result.crop_failed is True
    assert result.cropped_bytes is None
    assert len(result.warnings) >= 1
    assert len(result.preview_bytes) > 0

    preview = _decode_jpg(result.preview_bytes)
    assert max(preview.shape[:2]) <= 1000


def test_corrupt_image_bytes_returns_crop_failed() -> None:
    cropper = CardCropper()
    result = cropper.crop_card(b"not-a-valid-image")
    assert result.crop_failed is True
    assert result.cropped_bytes is None
    assert len(result.warnings) >= 1


def test_downscale_image_bytes_preserves_aspect_and_bounds() -> None:
    img = np.full((2400, 1600, 3), (100, 150, 200), dtype=np.uint8)
    raw = _encode_jpg(img)
    out = downscale_image_bytes(raw, max_long_side=1000, quality=85)
    with Image.open(io.BytesIO(out)) as pil_img:
        w, h = pil_img.size
        assert max(w, h) == 1000
        assert h == 1000
        assert abs(w - 667) <= 1


def test_pair_raw_images_odd_count_flags_trailing_unpaired() -> None:
    paths = [
        "batches/b1/raw/IMG_001.jpg",
        "batches/b1/raw/IMG_002.jpg",
        "batches/b1/raw/IMG_003.jpg",
        "batches/b1/raw/notes.txt",  # Non-image should be ignored
    ]
    pairs, unpaired = pair_raw_images(paths)
    assert pairs == [("batches/b1/raw/IMG_001.jpg", "batches/b1/raw/IMG_002.jpg")]
    assert unpaired == ["batches/b1/raw/IMG_003.jpg"]


def test_pair_raw_images_subfolder_mode_and_natural_sort() -> None:
    paths = [
        "batches/b1/raw/card_10/photo_back.png",
        "batches/b1/raw/card_10/photo_front.png",
        "batches/b1/raw/card_2/02.jpg",
        "batches/b1/raw/card_2/01.jpg",
        "batches/b1/raw/card_1/only_front.webp",
    ]
    pairs, unpaired = pair_raw_images(paths)
    assert pairs == [
        ("batches/b1/raw/card_1/only_front.webp", None),
        ("batches/b1/raw/card_2/01.jpg", "batches/b1/raw/card_2/02.jpg"),
        ("batches/b1/raw/card_10/photo_front.png", "batches/b1/raw/card_10/photo_back.png"),
    ]
    assert unpaired == []


def test_prep_batch_images_20_photos_produces_10_clean_pairs_and_manifest() -> None:
    storage = InMemoryStorage()
    batch_id = "batch-20"

    for i in range(1, 21):
        # Alternate slightly different tilt angles across 20 photos (10 front/back pairs)
        angle = 8.0 if i % 2 == 1 else -10.0
        img_bytes = _make_synthetic_raw_card_scene(angle_deg=angle, seed=i)
        storage.write_bytes(f"batches/{batch_id}/raw/IMG_{i:02d}.jpg", img_bytes)

    prepped, previews, manifest = prep_batch_images(storage, batch_id)

    assert len(prepped) == 10
    assert len(previews) == 20
    assert isinstance(manifest, BatchManifest)
    assert manifest.batch_id == batch_id
    assert len(manifest.cards) == 10
    assert manifest.unpaired_files == []

    for idx, info in enumerate(prepped):
        assert info.card_id == f"card_{idx + 1:03d}"
        assert info.pair_index == idx
        assert not info.crop_failed
        assert not info.is_slab
        assert info.cropped_front == f"batches/{batch_id}/cropped/{info.card_id}_front.jpg"
        assert info.cropped_back == f"batches/{batch_id}/cropped/{info.card_id}_back.jpg"
        assert storage.exists(info.cropped_front)
        assert storage.exists(info.cropped_back)

        # Full-size crops saved at 1000x1400
        full_front = _decode_jpg(storage.read_bytes(info.cropped_front))
        assert full_front.shape[:2] == (1400, 1000)

        # Previews downscaled to <= 1000 px on long side
        front_prev = _decode_jpg(previews[f"{info.card_id}_front"])
        back_prev = _decode_jpg(previews[f"{info.card_id}_back"])
        assert max(front_prev.shape[:2]) <= 1000
        assert max(back_prev.shape[:2]) <= 1000

    # Manifest saved in storage
    assert storage.exists(f"batches/{batch_id}/manifest.json")
    saved_manifest = BatchManifest.model_validate_json(
        storage.read_bytes(f"batches/{batch_id}/manifest.json").decode("utf-8")
    )
    assert len(saved_manifest.cards) == 10
    assert all(c.status == CardStatus.PREPPED for c in saved_manifest.cards)


def test_prep_batch_images_odd_count_and_failed_crop_recorded_in_manifest() -> None:
    storage = InMemoryStorage()
    batch_id = "batch-odd"

    storage.write_bytes(
        f"batches/{batch_id}/raw/01.jpg",
        _make_synthetic_raw_card_scene(angle_deg=5.0, seed=1),
    )
    # Blank dark image as back of card_001
    rng = np.random.default_rng(123)
    blank_dark = rng.integers(10, 30, size=(1200, 900, 3), dtype=np.uint8)
    storage.write_bytes(f"batches/{batch_id}/raw/02.jpg", _encode_jpg(blank_dark))
    # Trailing unpaired 3rd image
    storage.write_bytes(
        f"batches/{batch_id}/raw/03.jpg",
        _make_synthetic_raw_card_scene(angle_deg=0.0, seed=3),
    )

    prepped, previews, manifest = prep_batch_images(storage, batch_id)
    assert len(prepped) == 1
    card_info = prepped[0]
    assert card_info.crop_failed is True
    assert card_info.cropped_front is not None
    assert card_info.cropped_back is None
    assert len(card_info.warnings) >= 1

    # Failed crop still has preview so Claude can inspect it
    assert f"{card_info.card_id}_front" in previews
    assert f"{card_info.card_id}_back" in previews

    assert manifest.unpaired_files == [f"batches/{batch_id}/raw/03.jpg"]
    assert manifest.cards[0].status == CardStatus.CROP_FAILED


def test_prep_batch_images_pagination_and_subfolder_mode() -> None:
    storage = InMemoryStorage()
    batch_id = "batch-sub"

    for c_idx in range(1, 4):
        front = _make_synthetic_raw_card_scene(angle_deg=6.0, seed=c_idx * 2)
        back = _make_synthetic_slab_scene(angle_deg=-3.0, seed=c_idx * 2 + 1)
        storage.write_bytes(f"batches/{batch_id}/raw/card_{c_idx}/front.jpg", front)
        storage.write_bytes(f"batches/{batch_id}/raw/card_{c_idx}/back.jpg", back)

    p1, _, m1 = prep_batch_images(storage, batch_id, max_cards=2, offset=0)
    assert [c.card_id for c in p1] == ["card_001", "card_002"]
    assert len(m1.cards) == 2

    p2, _, m2 = prep_batch_images(storage, batch_id, max_cards=2, offset=2)
    assert [c.card_id for c in p2] == ["card_003"]
    assert len(m2.cards) == 3
    assert [PurePosixPath(c.raw_front).parent.name for c in m2.cards] == [
        "card_1",
        "card_2",
        "card_3",
    ]
