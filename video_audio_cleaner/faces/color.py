"""Float32 LAB color matching, low-frequency L* lock, remake relighting, and MTF/motion PSF."""
from __future__ import annotations

from typing import Optional

import cv2
import numpy as np


def rgb_to_lab_f32(rgb: np.ndarray) -> np.ndarray:
    """Convert float32 RGB [0, 1] -> OpenCV float32 CIE LAB (L in 0..100, a/b in -127..127)."""
    x = np.clip(rgb.astype(np.float32), 0.0, 1.0)
    return cv2.cvtColor(x, cv2.COLOR_RGB2LAB)


def lab_to_rgb_f32(lab: np.ndarray) -> np.ndarray:
    x = cv2.cvtColor(lab.astype(np.float32), cv2.COLOR_LAB2RGB)
    return np.clip(x, 0.0, 1.0).astype(np.float32)


def match_lab_clamped(
    restored_rgb: np.ndarray,
    target_rgb: np.ndarray,
    mask: np.ndarray,
    *,
    std_clamp: tuple[float, float] = (0.7, 1.4),
    luma_lock_sigma: Optional[float] = 64.0,
) -> np.ndarray:
    """Match restored crop LAB mean/std to target crop inside mask, with optional low-freq L* lock."""
    m = mask > 0.35
    if int(m.sum()) < 64:
        return restored_rgb.astype(np.float32)

    lab_r = rgb_to_lab_f32(restored_rgb)
    lab_t = rgb_to_lab_f32(target_rgb)
    out = lab_r.copy()
    for ch in range(3):
        r_vals = lab_r[..., ch][m]
        t_vals = lab_t[..., ch][m]
        r_mu, r_sd = float(r_vals.mean()), max(float(r_vals.std()), 1e-3)
        t_mu, t_sd = float(t_vals.mean()), max(float(t_vals.std()), 1e-3)
        gain = float(np.clip(t_sd / r_sd, std_clamp[0], std_clamp[1]))
        out[..., ch] = (lab_r[..., ch] - r_mu) * gain + t_mu

    # Low-frequency L* lock preserves real scene shading across the face (Carbon Plan §2.7)
    if luma_lock_sigma and luma_lock_sigma > 0:
        lr_low = cv2.GaussianBlur(out[..., 0], (0, 0), float(luma_lock_sigma))
        lt_low = cv2.GaussianBlur(lab_t[..., 0], (0, 0), float(luma_lock_sigma))
        out[..., 0] = np.clip(out[..., 0] + (lt_low - lr_low) * 0.75, 0.0, 100.0)

    return lab_to_rgb_f32(out)


def relight_from_remake(
    face_crop_rgb: np.ndarray,
    remade_crop_rgb: np.ndarray,
    mask: np.ndarray,
    *,
    light_scale: float = 0.16,
    clarity: float = 0.25,
) -> np.ndarray:
    """Transfer broad lighting & subtle clarity from a remade scene crop onto a restored face.

    Adapted from /Users/ofir/git/colorize_pictures_v2/colorize/pipeline/faceblend.py (`relight`).
    """
    m = np.clip(mask.astype(np.float32), 0.0, 1.0)
    core = m > 0.5
    if int(core.sum()) < 64:
        return face_crop_rgb.astype(np.float32)

    L = cv2.cvtColor(np.clip(face_crop_rgb, 0, 1).astype(np.float32), cv2.COLOR_RGB2GRAY)
    P = cv2.cvtColor(np.clip(remade_crop_rgb, 0, 1).astype(np.float32), cv2.COLOR_RGB2GRAY)
    s = max(8.0, light_scale * float(face_crop_rgb.shape[1]))
    norm = np.maximum(cv2.GaussianBlur(m, (0, 0), s), 1e-3)
    Ls = cv2.GaussianBlur(L * m, (0, 0), s) / norm
    Ps = cv2.GaussianBlur(P * m, (0, 0), s) / norm
    ratio = Ps / np.maximum(Ls, 1e-3)
    ratio = np.clip(ratio / max(float(np.median(ratio[core])), 1e-3), 0.65, 1.45)
    out = np.clip(face_crop_rgb * (1.0 + (ratio - 1.0) * m)[..., None], 0.0, 1.0)
    if clarity > 0:
        lo = cv2.cvtColor(out.astype(np.float32), cv2.COLOR_RGB2GRAY)
        detail = lo - cv2.GaussianBlur(lo, (0, 0), max(2.0, 0.035 * face_crop_rgb.shape[1]))
        out = np.clip(out + (clarity * detail * m)[..., None], 0.0, 1.0)
    return out.astype(np.float32)


def apply_mtf_and_motion_psf(
    crop512_rgb: np.ndarray,
    *,
    face_w_frame: float,
    sharpness_t: float,
    sharpness_p95: float,
    sigma_frame_range: tuple[float, float] = (0.35, 1.8),
    velocity_frame: tuple[float, float] = (0.0, 0.0),
) -> np.ndarray:
    """Match restored face MTF & directional motion blur to the frame (Carbon Plan Bug 2 fix).

    sigma_crop = sigma_frame * (512 / face_w_frame), using an absolute sharpness reference
    so uniformly soft shots receive realistic softening and faces of different sizes match.
    """
    s_lo, s_hi = sigma_frame_range
    ratio = float(np.clip(sharpness_t / max(sharpness_p95, 1e-3), 0.0, 1.0))
    sigma_frame = float(np.clip(s_hi - (s_hi - s_lo) * ratio, s_lo, s_hi))
    scale = 512.0 / max(face_w_frame, 24.0)
    sigma_crop = float(np.clip(sigma_frame * scale, 0.0, 8.0))
    out = crop512_rgb.astype(np.float32)
    if sigma_crop >= 0.35:
        out = cv2.GaussianBlur(out, (0, 0), sigma_crop)

    vx, vy = float(velocity_frame[0]), float(velocity_frame[1])
    speed = float(np.hypot(vx, vy))
    if speed > 2.0:
        length = int(round(np.clip(0.45 * speed * scale, 3.0, 21.0)))
        if length % 2 == 0:
            length += 1
        k = np.zeros((length, length), dtype=np.float32)
        c = length // 2
        angle = np.arctan2(vy, vx)
        dx, dy = np.cos(angle), np.sin(angle)
        for step in range(-c, c + 1):
            px = int(round(c + step * dx))
            py = int(round(c + step * dy))
            if 0 <= px < length and 0 <= py < length:
                k[py, px] = 1.0
        ksum = float(k.sum())
        if ksum > 0:
            k /= ksum
            out = cv2.filter2D(out, -1, k, borderType=cv2.BORDER_REPLICATE)
    return np.clip(out, 0.0, 1.0).astype(np.float32)
