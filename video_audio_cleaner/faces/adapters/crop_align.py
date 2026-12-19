"""Canonical 5-point face alignment templates, forward/inverse warps, and sharpness metrics."""
from __future__ import annotations

import cv2
import numpy as np

# Standard InsightFace ArcFace 112x112 5-point template (left eye, right eye, nose, left mouth, right mouth)
ARCFACE_112 = np.array(
    [
        [38.2946, 51.6963],
        [73.5318, 51.5014],
        [56.0252, 71.7366],
        [41.5493, 92.3655],
        [70.7299, 92.2041],
    ],
    dtype=np.float32,
)

# InsightFace / FaceFusion arcface_128 (diff_x=8.0, ratio=1.0 at 128; scaled linearly for 256)
ARCFACE_128 = (ARCFACE_112 + np.array([8.0, 0.0], dtype=np.float32)).astype(np.float32)
ARCFACE_256 = (ARCFACE_128 * 2.0).astype(np.float32)

# FFHQ 512x512 template (CodeFormer, GFPGAN v1.4, BiSeNet face parser)
FFHQ_512 = np.array(
    [
        [192.98138, 239.94708],
        [318.90277, 240.19360],
        [256.63416, 314.01935],
        [201.26117, 371.41043],
        [313.08905, 371.15118],
    ],
    dtype=np.float32,
)

TEMPLATES: dict[str, tuple[np.ndarray, int]] = {
    "arcface_112": (ARCFACE_112, 112),
    "arcface_128": (ARCFACE_128, 128),
    "arcface_256": (ARCFACE_256, 256),
    "ffhq_512": (FFHQ_512, 512),
    "ffhq_256": (FFHQ_512 * 0.5, 256),
}


def order_kps5(kps: np.ndarray) -> np.ndarray:
    """Ensure 5-point landmarks are float32 (5, 2) with left eye before right eye."""
    lm = np.asarray(kps, dtype=np.float32).reshape(5, 2).copy()
    if lm[0, 0] > lm[1, 0]:
        lm = lm[[1, 0, 2, 4, 3]]
    return lm


def estimate_affine(kps5: np.ndarray, template_name: str) -> tuple[np.ndarray, int]:
    """Return 2x3 similarity transform M mapping image -> template, and crop size."""
    dst, size = TEMPLATES[template_name]
    src = order_kps5(kps5)
    M, _ = cv2.estimateAffinePartial2D(src, dst, method=cv2.LMEDS)
    if M is None:
        M, _ = cv2.estimateAffinePartial2D(src, dst, method=cv2.RANSAC)
    if M is None:
        raise ValueError("Could not estimate face similarity transform")
    return M.astype(np.float32), size


def warp_face(img: np.ndarray, kps5: np.ndarray, template_name: str) -> tuple[np.ndarray, np.ndarray]:
    """Align face into canonical crop; returns (crop, M)."""
    M, size = estimate_affine(kps5, template_name)
    crop = cv2.warpAffine(
        img,
        M,
        (size, size),
        flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_REPLICATE,
    )
    return crop, M


def warp_with_matrix(img: np.ndarray, M: np.ndarray, size: int) -> np.ndarray:
    return cv2.warpAffine(
        img,
        M.astype(np.float32),
        (size, size),
        flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_REPLICATE,
    )


def paste_back(
    base_rgb: np.ndarray,
    crop_rgb: np.ndarray,
    mask_crop: np.ndarray,
    M: np.ndarray,
) -> np.ndarray:
    """Composite float32 RGB [0, 1] crop onto uint8 or float32 base image using ROI-clipped inverse warp.

    Warping only the tight bounding box of the mapped crop corners (instead of the full HD frame)
    gives identical pixels while running ~20-25x faster and using ~25x less memory.
    """
    h, w = base_rgb.shape[:2]
    ch, cw = crop_rgb.shape[:2]
    inv_M = cv2.invertAffineTransform(M.astype(np.float32))

    # Map the 4 corners of the crop into base-frame coordinates to find tight ROI
    corners = np.array([[0, 0, 1], [cw, 0, 1], [cw, ch, 1], [0, ch, 1]], dtype=np.float32)
    mapped = corners @ inv_M.T
    x0 = max(0, int(np.floor(mapped[:, 0].min())) - 4)
    y0 = max(0, int(np.floor(mapped[:, 1].min())) - 4)
    x1 = min(w, int(np.ceil(mapped[:, 0].max())) + 4)
    y1 = min(h, int(np.ceil(mapped[:, 1].max())) + 4)
    if x1 <= x0 or y1 <= y0:
        return base_rgb

    rw, rh = x1 - x0, y1 - y0
    roi_M = inv_M.copy()
    roi_M[0, 2] -= float(x0)
    roi_M[1, 2] -= float(y0)

    warped = cv2.warpAffine(
        crop_rgb.astype(np.float32),
        roi_M,
        (rw, rh),
        flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_REPLICATE,
    )
    alpha = cv2.warpAffine(
        mask_crop.astype(np.float32),
        roi_M,
        (rw, rh),
        flags=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=0.0,
    )
    alpha = np.clip(alpha, 0.0, 1.0)[..., None]

    if base_rgb.dtype == np.uint8:
        roi_f = base_rgb[y0:y1, x0:x1].astype(np.float32) / 255.0
        blended = np.clip(roi_f * (1.0 - alpha) + warped * alpha, 0.0, 1.0)
        base_rgb[y0:y1, x0:x1] = (blended * 255.0 + 0.5).astype(np.uint8)
        return base_rgb

    out = base_rgb.astype(np.float32, copy=True)
    roi = out[y0:y1, x0:x1]
    out[y0:y1, x0:x1] = np.clip(roi * (1.0 - alpha) + warped * alpha, 0.0, 1.0)
    return out


def warp_to_roi_patch(
    crop_rgb: np.ndarray,
    mask_crop: np.ndarray,
    M: np.ndarray,
    frame_w: int,
    frame_h: int,
) -> Optional[tuple[int, int, np.ndarray, np.ndarray]]:
    """Warp a float32 [0,1] face crop & mask into a tight uint8 frame-space ROI `(x0, y0, rgb_u8, alpha_u8)`."""
    ch, cw = crop_rgb.shape[:2]
    inv_M = cv2.invertAffineTransform(M.astype(np.float32))
    corners = np.array([[0, 0, 1], [cw, 0, 1], [cw, ch, 1], [0, ch, 1]], dtype=np.float32)
    mapped = corners @ inv_M.T
    x0 = max(0, int(np.floor(mapped[:, 0].min())) - 4)
    y0 = max(0, int(np.floor(mapped[:, 1].min())) - 4)
    x1 = min(frame_w, int(np.ceil(mapped[:, 0].max())) + 4)
    y1 = min(frame_h, int(np.ceil(mapped[:, 1].max())) + 4)
    if x1 <= x0 or y1 <= y0:
        return None

    rw, rh = x1 - x0, y1 - y0
    roi_M = inv_M.copy()
    roi_M[0, 2] -= float(x0)
    roi_M[1, 2] -= float(y0)

    warped = cv2.warpAffine(
        crop_rgb.astype(np.float32),
        roi_M,
        (rw, rh),
        flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_REPLICATE,
    )
    alpha = cv2.warpAffine(
        mask_crop.astype(np.float32),
        roi_M,
        (rw, rh),
        flags=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=0.0,
    )
    rgb_u8 = (np.clip(warped, 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8)
    alpha_u8 = (np.clip(alpha, 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8)
    return x0, y0, rgb_u8, alpha_u8


def blend_roi_patch(
    base_rgb: np.ndarray,
    x0: int,
    y0: int,
    patch_rgb_u8: np.ndarray,
    patch_alpha_u8: np.ndarray,
    alpha_scale: float = 1.0,
) -> np.ndarray:
    """In-place composite a saved tight uint8 ROI patch onto a uint8 RGB frame."""
    rh, rw = patch_rgb_u8.shape[:2]
    y1, x1 = y0 + rh, x0 + rw
    alpha = (patch_alpha_u8.astype(np.float32) * (float(alpha_scale) / 255.0))[..., None]
    roi_f = base_rgb[y0:y1, x0:x1].astype(np.float32)
    blended = roi_f * (1.0 - alpha) + patch_rgb_u8.astype(np.float32) * alpha
    base_rgb[y0:y1, x0:x1] = np.clip(blended + 0.5, 0.0, 255.0).astype(np.uint8)
    return base_rgb


def canonical_sharpness(img_rgb: np.ndarray, kps5: np.ndarray) -> float:
    """Grain-stripped sharpness on canonical 112x112 aligned crop (Carbon Plan §2.4).

    112x112 warp -> grayscale -> 3x3 Gaussian (sigma=0.8) -> central 80x80 Laplacian variance.
    """
    crop, _ = warp_face(img_rgb, kps5, "arcface_112")
    if crop.dtype != np.float32:
        crop = crop.astype(np.float32) / (255.0 if crop.max() > 1.5 else 1.0)
    gray = cv2.cvtColor(crop, cv2.COLOR_RGB2GRAY) if crop.ndim == 3 else crop
    smooth = cv2.GaussianBlur(gray, (3, 3), 0.8)
    center = smooth[16:96, 16:96]
    lap = cv2.Laplacian(center, cv2.CV_32F)
    return float(lap.var()) * (255.0 ** 2)


def face_width_from_kps(kps5: np.ndarray) -> float:
    """Robust face width proxy in pixels from 5-pt landmarks (~2.6x inter-ocular distance)."""
    lm = order_kps5(kps5)
    iod = float(np.linalg.norm(lm[1] - lm[0]))
    return max(1.0, iod * 2.6)
