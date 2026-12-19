"""OpenCV card/slab cropping, pairing, downscaling, and batch preparation."""

from __future__ import annotations

import inspect
import io
import logging
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageOps

from ebay_lister.models import BatchManifest, CardStatus, ManifestCard, PreppedCardInfo

logger = logging.getLogger(__name__)

IMAGE_EXTENSIONS: frozenset[str] = frozenset({".jpg", ".jpeg", ".png", ".webp"})

MIN_CARD_AREA_RATIO = 0.05
MAX_CARD_AREA_RATIO = 0.96
MIN_SOLIDITY = 0.75
MIN_EXTENT = 0.65
MIN_CONTOUR_GRADIENT = 15.0
MIN_OTSU_CONTRAST = 12.0

SLAB_ASPECT_THRESHOLD = 0.655
RAW_CARD_WIDTH = 1000
RAW_CARD_HEIGHT = 1400  # Exact 2.5 x 3.5 portrait aspect ratio
SLAB_WIDTH = 1200

AUTO_LEVELS_BLEND = 0.35
FULL_JPEG_QUALITY = 92
PREVIEW_MAX_LONG_SIDE = 1000
PREVIEW_JPEG_QUALITY = 85


@dataclass
class CropResult:
    """Result of cropping a single card or graded slab image."""

    cropped_bytes: bytes | None
    preview_bytes: bytes
    is_slab: bool = False
    crop_failed: bool = False
    warnings: list[str] = field(default_factory=list)


def _natural_sort_key(value: str) -> list[int | str]:
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", value)]


def _encode_bgr_jpeg(image: np.ndarray, quality: int) -> bytes:
    ok, buf = cv2.imencode(".jpg", image, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
    if not ok:
        raise ValueError("Failed to encode image as JPEG.")
    return buf.tobytes()


def _downscale_bgr(image: np.ndarray, max_long_side: int = PREVIEW_MAX_LONG_SIDE) -> np.ndarray:
    h, w = image.shape[:2]
    long_side = max(h, w)
    if long_side <= max_long_side:
        return image
    scale = max_long_side / float(long_side)
    new_w = max(1, int(round(w * scale)))
    new_h = max(1, int(round(h * scale)))
    return cv2.resize(image, (new_w, new_h), interpolation=cv2.INTER_AREA)


def downscale_image_bytes(
    image_bytes: bytes,
    max_long_side: int = PREVIEW_MAX_LONG_SIDE,
    quality: int = PREVIEW_JPEG_QUALITY,
) -> bytes:
    """Downscale encoded image bytes preserving aspect ratio and output JPEG bytes."""
    if not image_bytes:
        raise ValueError("Cannot downscale empty image bytes.")

    with Image.open(io.BytesIO(image_bytes)) as img:
        img = ImageOps.exif_transpose(img)
        if img.mode != "RGB":
            img = img.convert("RGB")
        w, h = img.size
        long_side = max(w, h)
        if long_side > max_long_side:
            scale = max_long_side / float(long_side)
            new_w = max(1, int(round(w * scale)))
            new_h = max(1, int(round(h * scale)))
            img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=quality)
        return out.getvalue()


def _order_corners(pts: np.ndarray) -> np.ndarray:
    """Order 4 points as (top-left, top-right, bottom-right, bottom-left)."""
    pts = np.asarray(pts, dtype=np.float32).reshape(4, 2)
    s = pts.sum(axis=1)
    diff = np.diff(pts, axis=1).reshape(4)

    tl_idx = int(np.argmin(s))
    br_idx = int(np.argmax(s))
    tr_idx = int(np.argmin(diff))
    bl_idx = int(np.argmax(diff))

    if len({tl_idx, tr_idx, br_idx, bl_idx}) == 4:
        return np.array([pts[tl_idx], pts[tr_idx], pts[br_idx], pts[bl_idx]], dtype=np.float32)

    # Fallback for near-45-degree orientations: sort clockwise around centroid
    center = pts.mean(axis=0)
    angles = np.arctan2(pts[:, 1] - center[1], pts[:, 0] - center[0])
    ordered = pts[np.argsort(angles)]
    # Rotate list so top-leftmost point (smallest x+y) is first
    start = int(np.argmin(ordered.sum(axis=1)))
    return np.roll(ordered, -start, axis=0).astype(np.float32)


def _apply_light_auto_levels(
    bgr: np.ndarray,
    blend: float = AUTO_LEVELS_BLEND,
) -> np.ndarray:
    """Apply gentle 1st-99th percentile luminance stretch in LAB color space."""
    blend = max(0.0, min(0.5, blend))
    lab = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB)
    l_chan, a_chan, b_chan = cv2.split(lab)
    p1, p99 = np.percentile(l_chan, [1.0, 99.0])
    if p99 - p1 <= 5.0:
        return bgr

    l_float = l_chan.astype(np.float32)
    l_stretched = np.clip((l_float - float(p1)) * (255.0 / float(p99 - p1)), 0.0, 255.0)
    l_out = np.clip((1.0 - blend) * l_float + blend * l_stretched, 0.0, 255.0).astype(np.uint8)
    merged = cv2.merge([l_out, a_chan, b_chan])
    return cv2.cvtColor(merged, cv2.COLOR_LAB2BGR)


class CardCropper:
    """Detects, perspective-warps, and lightly normalizes raw cards and graded slabs."""

    def __init__(
        self,
        *,
        min_area_ratio: float = MIN_CARD_AREA_RATIO,
        max_area_ratio: float = MAX_CARD_AREA_RATIO,
        min_solidity: float = MIN_SOLIDITY,
        slab_aspect_threshold: float = SLAB_ASPECT_THRESHOLD,
        auto_levels_blend: float = AUTO_LEVELS_BLEND,
        preview_max_long_side: int = PREVIEW_MAX_LONG_SIDE,
    ) -> None:
        self.min_area_ratio = min_area_ratio
        self.max_area_ratio = max_area_ratio
        self.min_solidity = min_solidity
        self.slab_aspect_threshold = slab_aspect_threshold
        self.auto_levels_blend = min(0.5, max(0.0, auto_levels_blend))
        self.preview_max_long_side = preview_max_long_side

    def _find_card_corners(self, image: np.ndarray) -> np.ndarray | None:
        h, w = image.shape[:2]
        img_area = float(h * w)
        if img_area <= 0:
            return None

        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        blurred = cv2.GaussianBlur(gray, (5, 5), 0)

        # 1. Otsu threshold (only retained when foreground/background contrast is meaningful)
        _, otsu_mask = cv2.threshold(blurred, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        fg_pixels = blurred[otsu_mask > 0]
        bg_pixels = blurred[otsu_mask == 0]
        if (
            fg_pixels.size == 0
            or bg_pixels.size == 0
            or (float(fg_pixels.mean()) - float(bg_pixels.mean())) < MIN_OTSU_CONTRAST
        ):
            otsu_mask = np.zeros_like(blurred)

        # 2. Adaptive threshold for uneven lighting, combined conservatively via Canny edges
        med = float(np.median(blurred))
        lower = max(20.0, 0.55 * med)
        upper = max(65.0, 1.3 * med)
        edges = cv2.Canny(blurred, lower, upper)
        edge_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5))
        edges_dilated = cv2.dilate(edges, edge_kernel, iterations=1)

        # Also check adaptive threshold only when image has sufficient dynamic range
        if float(np.percentile(blurred, 95) - np.percentile(blurred, 5)) >= MIN_OTSU_CONTRAST:
            block_size = max(15, (min(h, w) // 10) | 1)
            adaptive_mask = cv2.adaptiveThreshold(
                blurred,
                255,
                cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                cv2.THRESH_BINARY,
                block_size,
                -8,
            )
            # Only keep adaptive regions supported by Otsu or edges so noise specks stay suppressed
            adaptive_supported = cv2.bitwise_and(
                adaptive_mask, cv2.bitwise_or(otsu_mask, edges_dilated)
            )
            combined = cv2.bitwise_or(otsu_mask, cv2.bitwise_or(edges_dilated, adaptive_supported))
        else:
            combined = cv2.bitwise_or(otsu_mask, edges_dilated)

        # 3. Morphological close to bridge small edge gaps and unify slab label + card interior
        close_size = max(7, min(21, int(min(h, w) * 0.015) | 1))
        close_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (close_size, close_size))
        closed = cv2.morphologyEx(combined, cv2.MORPH_CLOSE, close_kernel)

        # Precompute dilated Sobel gradient magnitude to reject smooth vignettes or pure noise
        gx = cv2.Sobel(blurred, cv2.CV_32F, 1, 0, ksize=3)
        gy = cv2.Sobel(blurred, cv2.CV_32F, 0, 1, ksize=3)
        grad_mag = cv2.magnitude(gx, gy)
        grad_dilated = cv2.dilate(grad_mag, np.ones((7, 7), np.uint8))

        contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if not contours:
            return None

        contours = sorted(contours, key=cv2.contourArea, reverse=True)

        for contour in contours:
            area = float(cv2.contourArea(contour))
            area_ratio = area / img_area
            if area_ratio < self.min_area_ratio or area_ratio > self.max_area_ratio:
                continue

            hull = cv2.convexHull(contour)
            hull_area = float(cv2.contourArea(hull))
            if hull_area <= 0:
                continue
            solidity = area / hull_area
            if solidity < self.min_solidity:
                continue

            rect = cv2.minAreaRect(contour)
            rw, rh = rect[1]
            if rw <= 0 or rh <= 0:
                continue
            rect_area = float(rw * rh)
            extent = area / rect_area
            if extent < MIN_EXTENT:
                continue

            short_rect, long_rect = min(rw, rh), max(rw, rh)
            if short_rect / long_rect < 0.30:
                continue

            # Verify contour perimeter sits on genuine edge gradients
            pts_xy = contour.reshape(-1, 2)
            xs = np.clip(pts_xy[:, 0], 0, w - 1)
            ys = np.clip(pts_xy[:, 1], 0, h - 1)
            mean_grad = float(grad_dilated[ys, xs].mean())
            if mean_grad < MIN_CONTOUR_GRADIENT:
                continue

            # Try 4-corner polygon approximation first
            peri = cv2.arcLength(contour, True)
            for eps_factor in (0.02, 0.03, 0.04):
                approx = cv2.approxPolyDP(contour, eps_factor * peri, True)
                if len(approx) == 4 and cv2.isContourConvex(approx):
                    quad_area = float(cv2.contourArea(approx))
                    if quad_area >= 0.75 * area:
                        return approx.reshape(4, 2).astype(np.float32)

            # Fall back to minAreaRect box points when rectangular enough
            box = cv2.boxPoints(rect)
            return np.asarray(box, dtype=np.float32)

        return None

    def crop_card(self, image_bytes: bytes, force_slab: bool = False) -> CropResult:
        """Detect, perspective-correct, auto-level, and encode a card or graded slab."""
        if not image_bytes:
            return CropResult(
                cropped_bytes=None,
                preview_bytes=b"",
                is_slab=force_slab,
                crop_failed=True,
                warnings=["Empty image bytes; cannot decode."],
            )

        arr = np.frombuffer(image_bytes, dtype=np.uint8)
        try:
            image = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        except cv2.error:
            image = None

        if image is None or image.size == 0:
            return CropResult(
                cropped_bytes=None,
                preview_bytes=b"",
                is_slab=force_slab,
                crop_failed=True,
                warnings=["Failed to decode image bytes with OpenCV."],
            )

        corners = self._find_card_corners(image)
        if corners is None:
            preview_bgr = _downscale_bgr(image, self.preview_max_long_side)
            preview_bytes = _encode_bgr_jpeg(preview_bgr, PREVIEW_JPEG_QUALITY)
            return CropResult(
                cropped_bytes=None,
                preview_bytes=preview_bytes,
                is_slab=force_slab,
                crop_failed=True,
                warnings=[
                    "No valid card or slab contour detected; returning downscaled raw preview."
                ],
            )

        tl, tr, br, bl = _order_corners(corners)
        width_top = float(np.linalg.norm(tr - tl))
        width_bottom = float(np.linalg.norm(br - bl))
        height_left = float(np.linalg.norm(bl - tl))
        height_right = float(np.linalg.norm(br - tr))

        nat_w = 0.5 * (width_top + width_bottom)
        nat_h = 0.5 * (height_left + height_right)
        if nat_w < 10.0 or nat_h < 10.0:
            preview_bgr = _downscale_bgr(image, self.preview_max_long_side)
            preview_bytes = _encode_bgr_jpeg(preview_bgr, PREVIEW_JPEG_QUALITY)
            return CropResult(
                cropped_bytes=None,
                preview_bytes=preview_bytes,
                is_slab=force_slab,
                crop_failed=True,
                warnings=["Detected contour was too small after perspective measurement."],
            )

        short_side = min(nat_w, nat_h)
        long_side = max(nat_w, nat_h)
        aspect_ratio = short_side / long_side
        is_slab = bool(force_slab or aspect_ratio <= self.slab_aspect_threshold)

        # Normalize landscape-oriented cards/slabs to upright portrait
        if nat_w > nat_h:
            src_pts = np.array([bl, tl, tr, br], dtype=np.float32)
        else:
            src_pts = np.array([tl, tr, br, bl], dtype=np.float32)

        if is_slab:
            dst_w = SLAB_WIDTH
            dst_h = max(SLAB_WIDTH, int(round(SLAB_WIDTH * (long_side / short_side))))
        else:
            dst_w = RAW_CARD_WIDTH
            dst_h = RAW_CARD_HEIGHT

        dst_pts = np.array(
            [
                [0.0, 0.0],
                [float(dst_w - 1), 0.0],
                [float(dst_w - 1), float(dst_h - 1)],
                [0.0, float(dst_h - 1)],
            ],
            dtype=np.float32,
        )

        matrix = cv2.getPerspectiveTransform(src_pts, dst_pts)
        warped = cv2.warpPerspective(image, matrix, (dst_w, dst_h), flags=cv2.INTER_CUBIC)
        leveled = _apply_light_auto_levels(warped, blend=self.auto_levels_blend)

        cropped_bytes = _encode_bgr_jpeg(leveled, FULL_JPEG_QUALITY)
        preview_bgr = _downscale_bgr(leveled, self.preview_max_long_side)
        preview_bytes = _encode_bgr_jpeg(preview_bgr, PREVIEW_JPEG_QUALITY)

        return CropResult(
            cropped_bytes=cropped_bytes,
            preview_bytes=preview_bytes,
            is_slab=is_slab,
            crop_failed=False,
            warnings=[],
        )


def _is_image_path(path: str) -> bool:
    return PurePosixPath(path).suffix.lower() in IMAGE_EXTENSIONS


def _detect_subfolder_groups(
    image_paths: list[str],
) -> tuple[bool, dict[str, list[str]], list[str]]:
    """Determine if raw paths are organized in per-card subfolders under raw/."""
    parsed = [PurePosixPath(p.replace("\\", "/")) for p in image_paths]

    # Check if any path contains a 'raw' directory segment
    has_raw_segment = any("raw" in p.parts[:-1] for p in parsed)
    if has_raw_segment:
        groups: dict[str, list[str]] = defaultdict(list)
        loose: list[str] = []
        has_subfolder = False
        for orig, p in zip(image_paths, parsed, strict=True):
            parts = p.parts
            if "raw" in parts[:-1]:
                raw_idx = max(i for i, part in enumerate(parts[:-1]) if part == "raw")
                rel_parts = parts[raw_idx + 1 :]
                if len(rel_parts) >= 2:
                    has_subfolder = True
                    groups[rel_parts[0]].append(orig)
                else:
                    loose.append(orig)
            else:
                loose.append(orig)
        if has_subfolder:
            return True, dict(groups), loose
        return False, {}, []

    # No explicit 'raw' segment: check relative parent directories
    parents = [str(p.parent) for p in parsed]
    distinct_parents = {par for par in parents if par != "."}
    if len(distinct_parents) > 1:
        groups = defaultdict(list)
        loose = []
        for orig, p in zip(image_paths, parsed, strict=True):
            par = str(p.parent)
            if par == ".":
                loose.append(orig)
            else:
                groups[par].append(orig)
        return True, dict(groups), loose

    if len(distinct_parents) == 1 and len(image_paths) <= 2:
        has_side_hint = any(
            "front" in p.stem.lower() or "back" in p.stem.lower() for p in parsed
        )
        if has_side_hint:
            par = next(iter(distinct_parents))
            return True, {par: list(image_paths)}, []

    return False, {}, []


def _match_front_back(files: list[str]) -> tuple[tuple[str, str | None], list[str]]:
    """Pair files within one subfolder using front/back hints or natural sort order."""
    ordered = sorted(files, key=lambda p: _natural_sort_key(PurePosixPath(p).name))
    if len(ordered) == 1:
        return (ordered[0], None), []

    front_matches = [p for p in ordered if "front" in PurePosixPath(p).stem.lower()]
    back_matches = [p for p in ordered if "back" in PurePosixPath(p).stem.lower()]

    if front_matches and back_matches:
        front = front_matches[0]
        back = next((p for p in back_matches if p != front), None)
        if back is not None:
            extras = [p for p in ordered if p not in (front, back)]
            return (front, back), extras

    if len(ordered) >= 2 and front_matches and not back_matches:
        front = front_matches[0]
        back = next(p for p in ordered if p != front)
        extras = [p for p in ordered if p not in (front, back)]
        return (front, back), extras

    if len(ordered) >= 2 and back_matches and not front_matches:
        back = back_matches[0]
        front = next(p for p in ordered if p != back)
        extras = [p for p in ordered if p not in (front, back)]
        return (front, back), extras

    return (ordered[0], ordered[1]), ordered[2:]


def pair_raw_images(
    raw_paths: list[str],
) -> tuple[list[tuple[str, str | None]], list[str]]:
    """Pair raw image paths into (front, back) tuples and flag any unpaired files."""
    image_paths = [p for p in raw_paths if _is_image_path(p)]
    if not image_paths:
        return [], []

    is_subfolder, groups, loose = _detect_subfolder_groups(image_paths)
    if is_subfolder:
        pairs: list[tuple[str, str | None]] = []
        unpaired: list[str] = list(sorted(loose, key=_natural_sort_key))
        for folder in sorted(groups.keys(), key=_natural_sort_key):
            pair, extras = _match_front_back(groups[folder])
            pairs.append(pair)
            unpaired.extend(extras)
        return pairs, unpaired

    ordered = sorted(
        image_paths,
        key=lambda p: (_natural_sort_key(PurePosixPath(p).name), _natural_sort_key(p)),
    )
    pairs = []
    unpaired = []
    for idx in range(0, len(ordered), 2):
        if idx + 1 < len(ordered):
            pairs.append((ordered[idx], ordered[idx + 1]))
        else:
            unpaired.append(ordered[idx])
    return pairs, unpaired


def _storage_list(storage: Any, prefix: str) -> list[str]:
    for name in ("list_files", "list_objects", "list"):
        fn = getattr(storage, name, None)
        if callable(fn):
            return list(fn(prefix))
    raise AttributeError("Storage object must provide list_files(prefix) or list_objects(prefix).")


def _storage_read_bytes(storage: Any, path: str) -> bytes:
    for name in ("read_bytes", "download_bytes", "get_bytes"):
        fn = getattr(storage, name, None)
        if callable(fn):
            return bytes(fn(path))
    raise AttributeError("Storage object must provide read_bytes(path) or download_bytes(path).")


def _storage_write_bytes(
    storage: Any,
    path: str,
    data: bytes,
    content_type: str = "application/octet-stream",
) -> None:
    for name in ("write_bytes", "upload_bytes", "put_bytes"):
        fn = getattr(storage, name, None)
        if callable(fn):
            sig = inspect.signature(fn)
            if "content_type" in sig.parameters:
                fn(path, data, content_type=content_type)
            else:
                fn(path, data)
            return
    raise AttributeError(
        "Storage object must provide write_bytes(path, data) or upload_bytes(...)."
    )


def _storage_exists(storage: Any, path: str) -> bool:
    fn = getattr(storage, "exists", None)
    if callable(fn):
        return bool(fn(path))
    try:
        _storage_read_bytes(storage, path)
        return True
    except FileNotFoundError:
        return False
    except Exception:
        return False


def _load_manifest(storage: Any, batch_id: str) -> BatchManifest:
    for name in ("load_manifest", "read_manifest", "get_manifest"):
        fn = getattr(storage, name, None)
        if callable(fn):
            loaded = fn(batch_id)
            if isinstance(loaded, BatchManifest):
                return loaded
            if isinstance(loaded, dict):
                return BatchManifest.model_validate(loaded)
            if loaded is None:
                return BatchManifest(batch_id=batch_id)

    manifest_path = f"batches/{batch_id}/manifest.json"
    if _storage_exists(storage, manifest_path):
        raw = _storage_read_bytes(storage, manifest_path)
        return BatchManifest.model_validate_json(raw.decode("utf-8"))
    return BatchManifest(batch_id=batch_id)


def _save_manifest(storage: Any, manifest: BatchManifest) -> None:
    manifest.touch()
    for name in ("save_manifest", "write_manifest"):
        fn = getattr(storage, name, None)
        if callable(fn):
            fn(manifest)
            return

    manifest_path = f"batches/{manifest.batch_id}/manifest.json"
    _storage_write_bytes(
        storage,
        manifest_path,
        manifest.model_dump_json(indent=2).encode("utf-8"),
        content_type="application/json",
    )


def prep_batch_images(
    storage: Any,
    batch_id: str,
    max_cards: int | None = None,
    offset: int = 0,
    cropper: CardCropper | None = None,
) -> tuple[list[PreppedCardInfo], dict[str, bytes], BatchManifest]:
    """Pair, crop, save full-size crops, update manifest, and return downscaled previews."""
    if offset < 0:
        raise ValueError("offset must be >= 0")
    if max_cards is not None and max_cards < 0:
        raise ValueError("max_cards must be >= 0 or None")

    active_cropper = cropper or CardCropper()
    raw_prefix = f"batches/{batch_id}/raw/"
    raw_paths = _storage_list(storage, raw_prefix)
    pairs, unpaired = pair_raw_images(raw_paths)

    manifest = _load_manifest(storage, batch_id)
    manifest.unpaired_files = unpaired

    end = None if max_cards is None else offset + max_cards
    selected_pairs = list(enumerate(pairs))[offset:end]

    prepped_infos: list[PreppedCardInfo] = []
    preview_map: dict[str, bytes] = {}

    for pair_index, (raw_front, raw_back) in selected_pairs:
        card_id = f"card_{pair_index + 1:03d}"

        front_bytes = _storage_read_bytes(storage, raw_front)
        front_res = active_cropper.crop_card(front_bytes)
        if front_res.preview_bytes:
            preview_map[f"{card_id}_front"] = front_res.preview_bytes

        cropped_front_path: str | None = None
        if not front_res.crop_failed and front_res.cropped_bytes is not None:
            cropped_front_path = f"batches/{batch_id}/cropped/{card_id}_front.jpg"
            _storage_write_bytes(
                storage,
                cropped_front_path,
                front_res.cropped_bytes,
                content_type="image/jpeg",
            )

        back_res: CropResult | None = None
        cropped_back_path: str | None = None
        if raw_back is not None:
            back_bytes = _storage_read_bytes(storage, raw_back)
            back_res = active_cropper.crop_card(back_bytes, force_slab=front_res.is_slab)
            if back_res.preview_bytes:
                preview_map[f"{card_id}_back"] = back_res.preview_bytes

            if not back_res.crop_failed and back_res.cropped_bytes is not None:
                cropped_back_path = f"batches/{batch_id}/cropped/{card_id}_back.jpg"
                _storage_write_bytes(
                    storage,
                    cropped_back_path,
                    back_res.cropped_bytes,
                    content_type="image/jpeg",
                )

        warnings: list[str] = [f"front: {w}" for w in front_res.warnings]
        if back_res is not None:
            warnings.extend(f"back: {w}" for w in back_res.warnings)

        crop_failed = front_res.crop_failed or (back_res.crop_failed if back_res else False)
        is_slab = front_res.is_slab or (back_res.is_slab if back_res else False)
        new_status = CardStatus.CROP_FAILED if crop_failed else CardStatus.PREPPED

        info = PreppedCardInfo(
            card_id=card_id,
            pair_index=pair_index,
            raw_front=raw_front,
            raw_back=raw_back,
            cropped_front=cropped_front_path,
            cropped_back=cropped_back_path,
            crop_failed=crop_failed,
            is_slab=is_slab,
            warnings=warnings,
        )
        prepped_infos.append(info)

        existing = manifest.get_card(card_id)
        if existing is None:
            manifest.cards.append(
                ManifestCard(
                    card_id=card_id,
                    pair_index=pair_index,
                    raw_front=raw_front,
                    raw_back=raw_back,
                    cropped_front=cropped_front_path,
                    cropped_back=cropped_back_path,
                    crop_failed=crop_failed,
                    crop_warnings=warnings,
                    is_slab=is_slab,
                    status=new_status,
                )
            )
        else:
            existing.pair_index = pair_index
            existing.raw_front = raw_front
            existing.raw_back = raw_back
            existing.cropped_front = cropped_front_path
            existing.cropped_back = cropped_back_path
            existing.crop_failed = crop_failed
            existing.crop_warnings = warnings
            existing.is_slab = is_slab
            if existing.status in (CardStatus.STAGED, CardStatus.PREPPED, CardStatus.CROP_FAILED):
                existing.status = new_status

    manifest.cards.sort(key=lambda c: c.pair_index)
    _save_manifest(storage, manifest)
    return prepped_infos, preview_map, manifest
