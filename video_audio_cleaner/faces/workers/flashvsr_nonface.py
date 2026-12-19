"""Native streaming multi-frame video diffusion restoration using FlashVSR v1.1.

Runs Wan2.1-1.3B 1-step streaming video super-resolution with the Tiny Conditional
Decoder (`FlashVSRTinyLongPipeline`) natively on Apple Silicon MPS (or CUDA/CPU).

Key properties:
- Zero 2D optical-flow warping / sparse-keyframe ghosting (no double noses/fingers).
- Pre-downscales "pseudo-HD" VHS captures (~240p-300p optical resolution stored in 720p)
  before 4x diffusion so FlashVSR reconstructs crisp high-frequency textures instead of
  preserving VHS defocus blur.
- Exact 0-frame audio/video sync via explicit 4-frame causal lead padding (matching
  LQ_proj_in's 1-frame buffer + TCDecoder's 3-frame trim).
- Temporally locked global LAB white-balance neutralization to remove VHS green cast
  without introducing frame-to-frame color flicker.
- Scene-aware streaming: resets KV-cache & TCDecoder memory at real scene cuts so
  temporal context never bleeds across cuts.
"""

from __future__ import annotations

import gc
import json
import math
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

import cv2
import numpy as np
import torch
import torch.nn.functional as F
from einops import rearrange
from huggingface_hub import hf_hub_download, snapshot_download
from safetensors.torch import load_file
from scipy.ndimage import gaussian_filter1d

from video_audio_cleaner.faces.revamp_checkpoint import (
    DEFAULT_BLOCK_SEC,
    BlockSpec,
    block_overlap_path,
    block_video_path,
    contiguous_completed_prefix,
    load_checkpoint,
    plan_checkpoint_blocks,
    write_json_atomic,
)


class RevampCancelled(Exception):
    """Raised when a revamp run is cleanly cancelled between chunks or blocks."""


FLASHVSR_REPO = "JunhaoZhuang/FlashVSR-v1.1"
FLASHVSR_PROMPT_REPO = "1038lab/FlashVSR"
FLASHVSR_PROMPT_FILE = "Prompt.safetensors"


def _patch_wan_dit_for_mps() -> None:
    """Patch Wan2.1 RoPE & sinusoidal embeddings to use float32 instead of float64 on MPS."""
    from video_audio_cleaner.faces.vendor.flashvsr.models import wan_video_dit as _wdit
    from video_audio_cleaner.faces.vendor.flashvsr.pipelines import (
        flashvsr_full as _pfull,
        flashvsr_tiny as _ptiny,
        flashvsr_tiny_long as _plong,
    )

    if getattr(_wdit, "_mps_fp32_patched", False):
        return

    def sinusoidal_embedding_1d(dim: int, position: torch.Tensor) -> torch.Tensor:
        half_dim = max(dim // 2, 1)
        scale = torch.arange(half_dim, dtype=torch.float32, device=position.device)
        inv_freq = torch.pow(10000.0, -scale / half_dim)
        sinusoid = torch.outer(position.to(torch.float32), inv_freq)
        return torch.cat([torch.cos(sinusoid), torch.sin(sinusoid)], dim=1).to(position.dtype)

    def precompute_freqs_cis(dim: int, end: int = 1024, theta: float = 10000.0) -> torch.Tensor:
        half_dim = max(dim // 2, 1)
        base = torch.arange(0, dim, 2, dtype=torch.float32)[:half_dim]
        freqs = torch.pow(theta, -base / max(dim, 1))
        angles = torch.outer(torch.arange(end, dtype=torch.float32), freqs)
        return torch.polar(torch.ones_like(angles), angles)

    def rope_apply(x: torch.Tensor, freqs: torch.Tensor, num_heads: int) -> torch.Tensor:
        x = rearrange(x, "b s (n d) -> b s n d", n=num_heads)
        orig_dtype = x.dtype
        work_dtype = torch.float32 if orig_dtype in (torch.float16, torch.bfloat16) else orig_dtype
        reshaped = x.to(work_dtype).reshape(x.shape[0], x.shape[1], x.shape[2], -1, 2)
        x_complex = torch.view_as_complex(reshaped)
        freqs = freqs.to(dtype=x_complex.dtype, device=x_complex.device)
        x_out = torch.view_as_real(x_complex * freqs).flatten(2)
        return x_out.to(orig_dtype)

    _wdit.sinusoidal_embedding_1d = sinusoidal_embedding_1d
    _wdit.precompute_freqs_cis = precompute_freqs_cis
    _wdit.rope_apply = rope_apply
    _ptiny.sinusoidal_embedding_1d = sinusoidal_embedding_1d
    _plong.sinusoidal_embedding_1d = sinusoidal_embedding_1d
    _pfull.sinusoidal_embedding_1d = sinusoidal_embedding_1d
    _wdit._mps_fp32_patched = True


def resolve_flashvsr_weights(*, local_files_only: bool = False) -> tuple[Path, Path]:
    """Return `(model_dir, prompt_path)` from HF cache (downloading if needed)."""
    model_dir = Path(snapshot_download(FLASHVSR_REPO, local_files_only=local_files_only))
    prompt_path = Path(
        hf_hub_download(
            FLASHVSR_PROMPT_REPO,
            FLASHVSR_PROMPT_FILE,
            local_files_only=local_files_only,
        )
    )
    return model_dir, prompt_path


def compute_global_wb_shift(frames_rgb: np.ndarray, *, max_a_shift: float = 6.5, max_b_shift: float = 6.0) -> tuple[float, float]:
    """Estimate a single clip-wide LAB `(da, db)` shift to neutralize VHS green cast.

    Only applies a gentle, clamped correction computed across sampled frames so
    there is zero frame-to-frame color flicker.
    """
    step = max(1, len(frames_rgb) // 40)
    labs = np.stack([cv2.cvtColor(f, cv2.COLOR_RGB2LAB).astype(np.float32) for f in frames_rgb[::step]], axis=0)
    a_med = float(np.median(labs[..., 1]) - 128.0)
    b_med = float(np.median(labs[..., 2]) - 128.0)
    bright = labs[..., 0] > 165.0
    if int(bright.sum()) > 500:
        a_ref = float(np.median(labs[..., 1][bright]) - 128.0)
        b_ref = float(np.median(labs[..., 2][bright]) - 128.0)
    else:
        a_ref, b_ref = a_med, b_med

    # Remove green cast (negative a*) aggressively but safely; only softly trim excess yellow.
    da = float(np.clip(-0.70 * a_ref, 0.0, max_a_shift)) if a_ref < -1.5 else 0.0
    db = float(np.clip(-0.28 * (b_ref - 4.0), -max_b_shift, 0.0)) if b_ref > 8.0 else 0.0
    return da, db


def apply_global_wb_shift(frames_rgb: np.ndarray, da: float, db: float) -> np.ndarray:
    """Apply a constant LAB `(da, db)` shift across all RGB uint8 frames."""
    if abs(da) < 1e-3 and abs(db) < 1e-3:
        return frames_rgb
    out = np.empty_like(frames_rgb)
    for i in range(len(frames_rgb)):
        lab = cv2.cvtColor(frames_rgb[i], cv2.COLOR_RGB2LAB).astype(np.float32)
        lab[..., 1] = np.clip(lab[..., 1] + da, 0.0, 255.0)
        lab[..., 2] = np.clip(lab[..., 2] + db, 0.0, 255.0)
        out[i] = cv2.cvtColor(lab.astype(np.uint8), cv2.COLOR_LAB2RGB)
    return out


def stabilize_camera_sequence(
    frames_rgb: np.ndarray,
    segments: Sequence[tuple[int, int]],
    *,
    sigma: float = 4.5,
    max_shift_frac: float = 0.035,
    max_angle_rad: float = 0.025,
) -> tuple[np.ndarray, dict[str, float]]:
    """Smooth high-frequency handheld camera shake while preserving pans and zooms.

    Estimates rigid similarity motion pivoted at the frame center `(W/2, H/2)` so
    intentional optical zooms produce zero spurious translation, smooths `(tx, ty, angle)`
    per scene with a Gaussian low-pass filter, soft-clamps corrections inside a subtle
    border crop (`1 + 2*crop_frac`), and leaves intentional scale/zoom untouched.
    """
    n_total, h, w = frames_rgb.shape[:3]
    if n_total < 5:
        return frames_rgb, {"accel_before": 0.0, "accel_after": 0.0, "crop_zoom": 1.0}

    cx, cy = w * 0.5, h * 0.5
    max_x = max_shift_frac * w
    max_y = max_shift_frac * h
    out = np.empty_like(frames_rgb)
    all_raw_acc: list[np.ndarray] = []
    all_new_acc: list[np.ndarray] = []
    crop_zoom = 1.0

    for s0, s1 in segments:
        seg = frames_rgb[s0:s1]
        m_len = len(seg)
        if m_len < 5:
            out[s0:s1] = seg
            continue

        grays = [cv2.cvtColor(f, cv2.COLOR_RGB2GRAY) for f in seg]
        dtx = np.zeros(m_len, dtype=np.float64)
        dty = np.zeros(m_len, dtype=np.float64)
        da = np.zeros(m_len, dtype=np.float64)

        for i in range(1, m_len):
            pts = cv2.goodFeaturesToTrack(grays[i - 1], 300, 0.01, 12)
            if pts is None or len(pts) < 12:
                continue
            nxt, st, _ = cv2.calcOpticalFlowPyrLK(grays[i - 1], grays[i], pts, None)
            if nxt is None or st is None:
                continue
            good = st.ravel() == 1
            if int(good.sum()) < 10:
                continue
            p0 = pts[good].copy()
            p1 = nxt[good].copy()
            # Center coordinates around (cx, cy) so pure zoom has 0 translation!
            p0[:, 0, 0] -= cx
            p0[:, 0, 1] -= cy
            p1[:, 0, 0] -= cx
            p1[:, 0, 1] -= cy
            M, inl = cv2.estimateAffinePartial2D(p0, p1, method=cv2.RANSAC, ransacReprojThreshold=2.5)
            if M is None or (inl is not None and int(inl.sum()) < 8):
                continue
            ang = float(np.arctan2(M[1, 0], M[0, 0]))
            tx_i, ty_i = float(M[0, 2]), float(M[1, 2])
            if abs(tx_i) > 0.08 * w or abs(ty_i) > 0.08 * h or abs(ang) > 0.08:
                continue
            dtx[i], dty[i], da[i] = tx_i, ty_i, ang

        tx = np.cumsum(dtx)
        ty = np.cumsum(dty)
        ang = np.cumsum(da)

        rx = gaussian_filter1d(tx, sigma, mode="nearest") - tx
        ry = gaussian_filter1d(ty, sigma, mode="nearest") - ty
        ra = gaussian_filter1d(ang, sigma, mode="nearest") - ang

        # Soft-clamp correction inside border budget so fast pans never expose edges.
        rx_c = max_x * np.tanh(rx / max(max_x, 1e-6))
        ry_c = max_y * np.tanh(ry / max(max_y, 1e-6))
        ra_c = max_angle_rad * np.tanh(ra / max(max_angle_rad, 1e-6))

        # Adaptive subtle zoom-in sized to p98 correction so borders stay crisp with zero black edges.
        need_x = float(np.percentile(np.abs(rx_c), 98)) / w
        need_y = float(np.percentile(np.abs(ry_c), 98)) / h
        need_rot = float(np.percentile(np.abs(ra_c), 98)) * 0.5
        seg_zoom = 1.0 + 2.0 * min(max_shift_frac, max(need_x, need_y) + need_rot)
        crop_zoom = max(crop_zoom, seg_zoom)

        all_raw_acc.append(np.hypot(np.diff(tx, 2), np.diff(ty, 2)))
        all_new_acc.append(np.hypot(np.diff(tx + rx_c, 2), np.diff(ty + ry_c, 2)))

        for i in range(m_len):
            ca = math.cos(ra_c[i]) * seg_zoom
            sa = math.sin(ra_c[i]) * seg_zoom
            # Pivot rotation & subtle crop-zoom at frame center (cx, cy), plus stabilized shift
            M_warp = np.array(
                [
                    [ca, -sa, cx - ca * cx + sa * cy + rx_c[i] * seg_zoom],
                    [sa, ca, cy - sa * cx - ca * cy + ry_c[i] * seg_zoom],
                ],
                dtype=np.float32,
            )
            out[s0 + i] = cv2.warpAffine(
                seg[i],
                M_warp,
                (w, h),
                flags=cv2.INTER_LANCZOS4,
                borderMode=cv2.BORDER_REFLECT_101,
            )

    raw_a = float(np.mean(np.concatenate(all_raw_acc))) if all_raw_acc else 0.0
    new_a = float(np.mean(np.concatenate(all_new_acc))) if all_new_acc else 0.0
    return out, {
        "accel_before": round(raw_a, 3),
        "accel_after": round(new_a, 3),
        "crop_zoom": round(crop_zoom, 4),
    }


def compute_aspect_matched_pre_dims(
    src_w: int,
    src_h: int,
    *,
    max_target_w: int = 1536,
    max_target_h: int = 1152,
    scale: int = 4,
) -> tuple[int, int, int, int, int, int]:
    """Compute `(pre_w, pre_h, sw, sh, tw, th)` preserving source aspect ratio.

    Ensures `sw = pre_w * scale <= max_target_w` and `sh = pre_h * scale <= max_target_h`
    so the padded FlashVSR tensor `(tw, th)` (multiples of 128) has minimal padding overhead
    and `< 0.5%` aspect ratio error.
    """
    ar = src_w / float(src_h)
    max_pre_w = max_target_w // scale
    max_pre_h = max_target_h // scale
    if max_pre_w / float(max_pre_h) >= ar:
        pre_h = max_pre_h - (max_pre_h % 2)
        pre_w = int(round(pre_h * ar))
        pre_w -= pre_w % 2
    else:
        pre_w = max_pre_w - (max_pre_w % 2)
        pre_h = int(round(pre_w / ar))
        pre_h -= pre_h % 2
    pre_w = max(64, pre_w)
    pre_h = max(64, pre_h)
    sw, sh = pre_w * scale, pre_h * scale
    tw = math.ceil(sw / 128) * 128
    th = math.ceil(sh / 128) * 128
    return pre_w, pre_h, sw, sh, tw, th


@dataclass
class FlashVSRStats:
    frames: int
    scenes: int
    pre_size: tuple[int, int]
    flash_size: tuple[int, int]
    padded_size: tuple[int, int]
    out_size: tuple[int, int]
    wb_shift_lab: tuple[float, float]
    stabilized: bool
    stabilize_accel_before: float
    stabilize_accel_after: float
    stabilize_crop_zoom: float
    load_s: float
    infer_s: float
    encode_s: float
    s_per_frame: float
    peak_mem_gb: float
    sync_best_lag: int
    sync_mae_lag0: float


def _select_device() -> str:
    if torch.cuda.is_available():
        return "cuda"
    if hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
        return "mps"
    return "cpu"


def _clear_device_cache(device: str) -> None:
    gc.collect()
    if device.startswith("cuda"):
        torch.cuda.synchronize()
        torch.cuda.empty_cache()
    elif device.startswith("mps"):
        torch.mps.synchronize()
        torch.mps.empty_cache()
    if sys.platform == "darwin":
        try:
            import ctypes
            ctypes.CDLL("libSystem.B.dylib").malloc_zone_pressure_relief(None, 0)
        except Exception:
            pass


def _device_mem_gb(device: str) -> float:
    if device.startswith("cuda"):
        return torch.cuda.max_memory_allocated() / 1e9
    if device.startswith("mps"):
        return torch.mps.driver_allocated_memory() / 1e9
    return 0.0


def _init_flashvsr_tiny_long(
    model_dir: Path,
    prompt_path: Path,
    device: str,
    dtype: torch.dtype,
):
    _patch_wan_dit_for_mps()
    from video_audio_cleaner.faces.vendor.flashvsr import FlashVSRTinyLongPipeline, ModelManager
    from video_audio_cleaner.faces.vendor.flashvsr.models.TCDecoder import build_tcdecoder
    from video_audio_cleaner.faces.vendor.flashvsr.models.utils import Buffer_LQ4x_Proj

    ckpt = str(model_dir / "diffusion_pytorch_model_streaming_dmd.safetensors")
    lq_path = str(model_dir / "LQ_proj_in.ckpt")
    tcd_path = str(model_dir / "TCDecoder.ckpt")

    mm = ModelManager(torch_dtype=dtype, device="cpu")
    mm.load_models([ckpt])
    pipe = FlashVSRTinyLongPipeline.from_model_manager(mm, device=device)

    pipe.TCDecoder = build_tcdecoder([512, 256, 128, 128], device, dtype, 16 + 768)
    tcd_sd = torch.load(tcd_path, map_location="cpu", weights_only=True)
    pipe.TCDecoder.load_state_dict(tcd_sd, strict=False)
    pipe.TCDecoder.clean_mem()

    pipe.denoising_model().LQ_proj_in = Buffer_LQ4x_Proj(3, 1536, 1).to(device, dtype)
    lq_sd = torch.load(lq_path, map_location="cpu", weights_only=True)
    cleaned = {(k[len("LQ_proj_in.") :] if k.startswith("LQ_proj_in.") else k): v for k, v in lq_sd.items()}
    pipe.denoising_model().LQ_proj_in.load_state_dict(cleaned, strict=True)
    pipe.denoising_model().LQ_proj_in.to(device, dtype)

    pipe.to(device, dtype)
    pipe.enable_vram_management(num_persistent_param_in_dit=None)

    prompt_dict = load_file(str(prompt_path), device="cpu")
    ctx = list(prompt_dict.values())[0]
    pipe.init_cross_kv(context_tensor=ctx)
    pipe.load_models_to_device(["dit", "vae"])
    return pipe


def _prepare_segment_lq_tensor(
    seg_rgb: np.ndarray,
    pre_w: int,
    pre_h: int,
    sw: int,
    sh: int,
    tw: int,
    th: int,
    dtype: torch.dtype,
    lead: int = 0,
) -> tuple[torch.Tensor, int]:
    """Build CPU LQ tensor `[1, 3, aligned, th, tw]` aligned to `FlashVSRTinyLongPipeline`.

    With the fixed causal `Buffer_LQ4x_Proj` cache, `raw_out[k]` aligns 1-to-1 with
    `LQ_video[k]` (`lead = 0`) and `TCDecoder`'s `cond` tensor (`LQ_video[LQ_pre:LQ_cur]`).
    """
    n = len(seg_rgb)
    # FlashVSRTinyLongPipeline outputs `aligned - 4` frames; need `aligned >= max(25, n + 4)` with `(aligned - 1) % 8 == 0`.
    aligned = max(25, ((n + 3) // 8 + 1) * 8 + 1)
    if aligned - 4 < n:
        aligned += 8

    # Build directly on CPU in target dtype to keep RAM modest (~4 GB for 375 frames @ 1536x1152 bf16).
    vid = torch.empty((1, 3, aligned, th, tw), dtype=dtype, device="cpu")
    pad_w = tw - sw
    pad_h = th - sh

    # Cache resized frames per unique source index so lead/tail repeats don't recompute.
    cached_first: torch.Tensor | None = None
    cached_last: torch.Tensor | None = None

    for i in range(aligned):
        idx = min(max(i - lead, 0), n - 1)
        if idx == 0 and cached_first is not None:
            vid[0, :, i] = cached_first
            continue
        if idx == n - 1 and cached_last is not None:
            vid[0, :, i] = cached_last
            continue

        # Anti-aliased AREA downscale to true VHS optical resolution, then 4x bicubic into FlashVSR.
        lq_np = cv2.resize(seg_rgb[idx], (pre_w, pre_h), interpolation=cv2.INTER_AREA)
        fr = torch.from_numpy(lq_np).permute(2, 0, 1).unsqueeze(0).float().div_(255.0)
        up = F.interpolate(fr, size=(sh, sw), mode="bicubic", align_corners=False).clamp_(0.0, 1.0)
        if pad_h > 0 or pad_w > 0:
            up = F.pad(up, (0, pad_w, 0, pad_h), mode="replicate")
        norm = up.mul_(2.0).sub_(1.0).squeeze(0).to(dtype)
        vid[0, :, i] = norm
        if idx == 0:
            cached_first = norm
        elif idx == n - 1:
            cached_last = norm

    return vid, aligned


def _verify_sync_lag(src_rgb: np.ndarray, out_rgb: np.ndarray) -> tuple[int, float]:
    """Verify temporal alignment between source and restored frames (`0` = exact sync)."""
    n = min(len(src_rgb), len(out_rgb))
    step = max(1, n // 40)
    indices = list(range(4, max(5, n - 4), step))
    if not indices:
        return 0, 0.0
    src_s = {i: cv2.resize(src_rgb[i], (196, 152), interpolation=cv2.INTER_AREA).astype(np.float32) for i in indices}
    out_s = {}
    for i in indices:
        for lag in (-2, -1, 0, 1, 2):
            j = i + lag
            if 0 <= j < n and j not in out_s:
                out_s[j] = cv2.resize(out_rgb[j], (196, 152), interpolation=cv2.INTER_AREA).astype(np.float32)

    best_lag = 0
    best_mae = 1e9
    mae0 = 1e9
    for lag in (-2, -1, 0, 1, 2):
        errs = [float(np.mean(np.abs(src_s[i] - out_s[i + lag]))) for i in indices if (i + lag) in out_s]
        if not errs:
            continue
        m = float(np.mean(errs))
        if lag == 0:
            mae0 = m
        if m < best_mae:
            best_mae = m
            best_lag = lag
    return best_lag, mae0


def _probe_video_meta(src_video: Path) -> tuple[int, int, int]:
    """Return `(num_frames, width, height)` for `src_video` without loading all frames."""
    cap = cv2.VideoCapture(str(src_video))
    if not cap.isOpened():
        raise RuntimeError(f"Could not open source video: {src_video}")
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    n = int(round(cap.get(cv2.CAP_PROP_FRAME_COUNT)))
    if n <= 0:
        n = 0
        while True:
            ok, _ = cap.read()
            if not ok:
                break
            n += 1
    cap.release()
    if n <= 0 or w <= 0 or h <= 0:
        raise RuntimeError(f"No frames read from {src_video}")
    return n, w, h


def _read_video_range_rgb(src_video: Path, start: int, end: int) -> np.ndarray:
    """Read RGB uint8 frames `[start, end)` from an intra-frame source video (e.g. clean_1x.mov)."""
    count = max(0, end - start)
    if count == 0:
        raise ValueError(f"Empty frame range [{start}, {end})")
    cap = cv2.VideoCapture(str(src_video))
    if not cap.isOpened():
        raise RuntimeError(f"Could not open source video: {src_video}")
    if start > 0:
        cap.set(cv2.CAP_PROP_POS_FRAMES, start)
    frames: list[np.ndarray] = []
    for _ in range(count):
        ok, bgr = cap.read()
        if not ok:
            break
        frames.append(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB))
    cap.release()
    if not frames:
        raise RuntimeError(f"Could not read frames [{start}, {end}) from {src_video}")
    while len(frames) < count:
        frames.append(frames[-1].copy())
    return np.stack(frames, axis=0)


def compute_global_wb_shift_from_video(
    src_video: Path,
    n_total: int,
    *,
    max_a_shift: float = 6.5,
    max_b_shift: float = 6.0,
) -> tuple[float, float]:
    """Estimate a single clip-wide LAB `(da, db)` shift by sampling ~40 frames (<10 MB RAM)."""
    step = max(1, n_total // 40)
    indices = list(range(0, n_total, step))
    cap = cv2.VideoCapture(str(src_video))
    if not cap.isOpened():
        raise RuntimeError(f"Could not open source video: {src_video}")
    samples: list[np.ndarray] = []
    for idx in indices:
        cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
        ok, bgr = cap.read()
        if ok:
            samples.append(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB))
    cap.release()
    if not samples:
        return 0.0, 0.0
    return compute_global_wb_shift(np.stack(samples, axis=0), max_a_shift=max_a_shift, max_b_shift=max_b_shift)


def estimate_stabilization_matrices_from_video(
    src_video: Path,
    segments: Sequence[tuple[int, int]],
    *,
    sigma: float = 4.5,
    max_shift_frac: float = 0.035,
    max_angle_rad: float = 0.025,
) -> tuple[np.ndarray, dict[str, float]]:
    """Stream `src_video` 2 frames at a time and compute per-frame `(2, 3)` stabilization warps.

    Uses < 10 MB RAM even for multi-hour clips while matching `stabilize_camera_sequence`.
    """
    n_total, w, h = _probe_video_meta(src_video)
    identity = np.array([[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]], dtype=np.float32)
    mats = np.broadcast_to(identity, (n_total, 2, 3)).copy()
    if n_total < 5:
        return mats, {"accel_before": 0.0, "accel_after": 0.0, "crop_zoom": 1.0}

    cx, cy = w * 0.5, h * 0.5
    max_x = max_shift_frac * w
    max_y = max_shift_frac * h
    all_raw_acc: list[np.ndarray] = []
    all_new_acc: list[np.ndarray] = []
    crop_zoom = 1.0

    cap = cv2.VideoCapture(str(src_video))
    if not cap.isOpened():
        raise RuntimeError(f"Could not open source video: {src_video}")
    try:
        for s0, s1 in segments:
            m_len = s1 - s0
            if m_len < 5:
                continue
            cap.set(cv2.CAP_PROP_POS_FRAMES, s0)
            ok, bgr0 = cap.read()
            if not ok:
                continue
            prev_gray = cv2.cvtColor(bgr0, cv2.COLOR_BGR2GRAY)
            dtx = np.zeros(m_len, dtype=np.float64)
            dty = np.zeros(m_len, dtype=np.float64)
            da = np.zeros(m_len, dtype=np.float64)

            for i in range(1, m_len):
                ok, bgr = cap.read()
                if not ok:
                    break
                cur_gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
                pts = cv2.goodFeaturesToTrack(prev_gray, 300, 0.01, 12)
                if pts is not None and len(pts) >= 12:
                    nxt, st, _ = cv2.calcOpticalFlowPyrLK(prev_gray, cur_gray, pts, None)
                    if nxt is not None and st is not None:
                        good = st.ravel() == 1
                        if int(good.sum()) >= 10:
                            p0 = pts[good].copy()
                            p1 = nxt[good].copy()
                            p0[:, 0, 0] -= cx
                            p0[:, 0, 1] -= cy
                            p1[:, 0, 0] -= cx
                            p1[:, 0, 1] -= cy
                            M, inl = cv2.estimateAffinePartial2D(
                                p0, p1, method=cv2.RANSAC, ransacReprojThreshold=2.5
                            )
                            if M is not None and (inl is None or int(inl.sum()) >= 8):
                                ang = float(np.arctan2(M[1, 0], M[0, 0]))
                                tx_i, ty_i = float(M[0, 2]), float(M[1, 2])
                                if abs(tx_i) <= 0.08 * w and abs(ty_i) <= 0.08 * h and abs(ang) <= 0.08:
                                    dtx[i], dty[i], da[i] = tx_i, ty_i, ang
                prev_gray = cur_gray

            tx = np.cumsum(dtx)
            ty = np.cumsum(dty)
            ang = np.cumsum(da)

            rx = gaussian_filter1d(tx, sigma, mode="nearest") - tx
            ry = gaussian_filter1d(ty, sigma, mode="nearest") - ty
            ra = gaussian_filter1d(ang, sigma, mode="nearest") - ang

            rx_c = max_x * np.tanh(rx / max(max_x, 1e-6))
            ry_c = max_y * np.tanh(ry / max(max_y, 1e-6))
            ra_c = max_angle_rad * np.tanh(ra / max(max_angle_rad, 1e-6))

            need_x = float(np.percentile(np.abs(rx_c), 98)) / w
            need_y = float(np.percentile(np.abs(ry_c), 98)) / h
            need_rot = float(np.percentile(np.abs(ra_c), 98)) * 0.5
            seg_zoom = 1.0 + 2.0 * min(max_shift_frac, max(need_x, need_y) + need_rot)
            crop_zoom = max(crop_zoom, seg_zoom)

            all_raw_acc.append(np.hypot(np.diff(tx, 2), np.diff(ty, 2)))
            all_new_acc.append(np.hypot(np.diff(tx + rx_c, 2), np.diff(ty + ry_c, 2)))

            for i in range(m_len):
                ca = math.cos(ra_c[i]) * seg_zoom
                sa = math.sin(ra_c[i]) * seg_zoom
                mats[s0 + i] = np.array(
                    [
                        [ca, -sa, cx - ca * cx + sa * cy + rx_c[i] * seg_zoom],
                        [sa, ca, cy - sa * cx - ca * cy + ry_c[i] * seg_zoom],
                    ],
                    dtype=np.float32,
                )
    finally:
        cap.release()

    raw_a = float(np.mean(np.concatenate(all_raw_acc))) if all_raw_acc else 0.0
    new_a = float(np.mean(np.concatenate(all_new_acc))) if all_new_acc else 0.0
    return mats, {
        "accel_before": round(raw_a, 3),
        "accel_after": round(new_a, 3),
        "crop_zoom": round(crop_zoom, 4),
    }


def _apply_warp_and_wb_block(
    frames_rgb: np.ndarray,
    warp_mats: np.ndarray | None,
    da: float,
    db: float,
) -> np.ndarray:
    """Apply precomputed affine stabilization + locked global LAB white-balance to one block."""
    work = frames_rgb
    if warp_mats is not None:
        h, w = frames_rgb.shape[1:3]
        warped = np.empty_like(frames_rgb)
        for i in range(len(frames_rgb)):
            warped[i] = cv2.warpAffine(
                frames_rgb[i],
                warp_mats[i],
                (w, h),
                flags=cv2.INTER_LANCZOS4,
                borderMode=cv2.BORDER_REFLECT_101,
            )
        work = warped
    return apply_global_wb_shift(work, da, db)


def _encode_rgb_frames_mp4(
    frames_rgb: np.ndarray,
    out_path: Path,
    fps: float,
    *,
    crf: int = 14,
    preset: str = "fast",
) -> None:
    """Atomically encode RGB uint8 frames `[N, H, W, 3]` to MP4 with constant timescale."""
    n, h, w = frames_rgb.shape[:3]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(out_path.stem + ".tmp" + out_path.suffix)
    timescale = max(1000, int(round(fps * 1000)))
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{w}x{h}",
        "-r",
        f"{fps:.6f}",
        "-i",
        "-",
        "-c:v",
        "libx264",
        "-preset",
        preset,
        "-crf",
        str(crf),
        "-pix_fmt",
        "yuv420p",
        "-video_track_timescale",
        str(timescale),
        "-movflags",
        "+faststart",
        str(tmp_path),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    assert proc.stdin is not None
    try:
        for i in range(n):
            proc.stdin.write(frames_rgb[i].tobytes())
        proc.stdin.close()
        err = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
        rc = proc.wait()
    except Exception:
        proc.kill()
        proc.wait()
        tmp_path.unlink(missing_ok=True)
        raise
    if rc != 0:
        tmp_path.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg block encode failed (rc={rc}): {err[-400:]}")
    os.replace(tmp_path, out_path)


def concat_block_videos(block_paths: Sequence[Path], out_path: Path) -> None:
    """Zero-reencode atomic concatenation of block MP4s into `out_path`."""
    if not block_paths:
        raise ValueError("concat_block_videos called with empty block_paths")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(out_path.stem + ".tmp" + out_path.suffix)
    if len(block_paths) == 1:
        import shutil
        shutil.copy2(block_paths[0], tmp_path)
        os.replace(tmp_path, out_path)
        return
    list_path = out_path.with_name(out_path.stem + ".concat.txt")
    lines = []
    for p in block_paths:
        escaped = str(p.resolve()).replace("'", "'\\''")
        lines.append(f"file '{escaped}'")
    list_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(list_path),
        "-c",
        "copy",
        "-movflags",
        "+faststart",
        str(tmp_path),
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, start_new_session=True)
        if res.returncode != 0:
            tmp_path.unlink(missing_ok=True)
            raise RuntimeError(f"ffmpeg concat failed (rc={res.returncode}): {res.stderr[-400:]}")
        os.replace(tmp_path, out_path)
    finally:
        list_path.unlink(missing_ok=True)


def restore_nonface_flashvsr(
    src_video: Path,
    out_video: Path,
    *,
    scene_ids: Sequence[int] | None = None,
    out_size: tuple[int, int] | None = None,
    fps: float = 25.0,
    max_target_w: int = 1536,
    max_target_h: int = 1152,
    white_balance: bool = True,
    stabilize: bool = True,
    stabilize_sigma: float = 4.5,
    kv_ratio: float = 3.0,
    local_range: int = 11,
    seed: int = 1,
    local_files_only: bool = True,
    progress_cb: Callable[[int, int, str], None] | None = None,
    checkpoint_dir: Path | None = None,
    block_sec: float = DEFAULT_BLOCK_SEC,
    cancel_check: Callable[[], bool] | None = None,
    on_block_done: Callable[[int, int, int, int], None] | None = None,
    recycle_every_blocks: int = 12,
) -> FlashVSRStats:
    """Restore all frames of `src_video` using low-RAM, block-checkpointed FlashVSR v1.1.

    When `checkpoint_dir` is provided:
    - Computes global white balance + stabilization matrices once and saves them to `plan.json`.
    - Splits scenes into bounded `block_sec` blocks (with 32-frame preroll + 4-frame crossfade
      inside continuous shots, 0 overlap at scene cuts).
    - Atomically saves `blocks/block_XXXX.mp4` + `checkpoint.json` after every block so
      multi-hour runs use flat RAM and resume cleanly with minimal lost work.
    """
    n_total, src_w, src_h = _probe_video_meta(src_video)

    if scene_ids is None or len(scene_ids) != n_total:
        scene_ids = [0] * n_total

    # Group contiguous frame spans by scene_id.
    segments: list[tuple[int, int]] = []
    seg_start = 0
    for i in range(1, n_total):
        if scene_ids[i] != scene_ids[seg_start]:
            segments.append((seg_start, i))
            seg_start = i
    segments.append((seg_start, n_total))

    ephemeral_cp = checkpoint_dir is None
    work_dir = (
        Path(checkpoint_dir)
        if checkpoint_dir is not None
        else out_video.parent / f".{out_video.stem}_blocks"
    )
    work_dir.mkdir(parents=True, exist_ok=True)
    plan_path = work_dir / "plan.json"
    mats_path = work_dir / "stabilization_matrices.npy"
    cp_path = work_dir / "checkpoint.json"

    pre_w, pre_h, sw, sh, tw, th = compute_aspect_matched_pre_dims(
        src_w, src_h, max_target_w=max_target_w, max_target_h=max_target_h, scale=4
    )
    target_w, target_h = out_size if out_size is not None else (sw, sh)

    # Load existing global plan + blocks on resume, or compute once on fresh start.
    warp_mats: np.ndarray | None = None
    if plan_path.is_file():
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        blocks = [BlockSpec.from_dict(b) for b in plan["blocks"]]
        da, db = float(plan["wb_shift_lab"][0]), float(plan["wb_shift_lab"][1])
        stab_info = dict(plan["stab_info"])
        if stabilize and mats_path.is_file():
            warp_mats = np.load(mats_path)
    else:
        if cancel_check and cancel_check():
            raise RevampCancelled("Cancelled before stabilization")
        if stabilize:
            warp_mats, stab_info = estimate_stabilization_matrices_from_video(
                src_video, segments, sigma=stabilize_sigma
            )
            tmp_mats = work_dir / "stabilization_matrices.tmp.npy"
            np.save(tmp_mats, warp_mats)
            os.replace(tmp_mats, mats_path)
        else:
            warp_mats = None
            stab_info = {"accel_before": 0.0, "accel_after": 0.0, "crop_zoom": 1.0}

        if white_balance:
            da, db = compute_global_wb_shift_from_video(src_video, n_total)
        else:
            da, db = 0.0, 0.0

        blocks = plan_checkpoint_blocks(scene_ids, fps=fps, block_sec=block_sec)
        plan = {
            "version": 1,
            "frames": n_total,
            "scenes": len(segments),
            "fps": fps,
            "block_sec": float(block_sec),
            "src_size": [src_w, src_h],
            "pre_size": [pre_w, pre_h],
            "flash_size": [sw, sh],
            "padded_size": [tw, th],
            "out_size": [target_w, target_h],
            "wb_shift_lab": [round(da, 4), round(db, 4)],
            "stabilized": bool(stabilize),
            "stab_info": stab_info,
            "blocks": [b.to_dict() for b in blocks],
        }
        write_json_atomic(plan_path, plan)

    existing_cp = load_checkpoint(work_dir) or {}
    completed_set: set[int] = set()
    for idx_done in existing_cp.get("completed_blocks", []):
        p = block_video_path(work_dir, int(idx_done))
        if p.is_file() and p.stat().st_size > 0:
            completed_set.add(int(idx_done))

    total_chunks = sum(b.chunks for b in blocks)
    chunks_done = sum(b.chunks for b in blocks if b.index in completed_set)
    blocks_remaining = [b for b in blocks if b.index not in completed_set]

    device = _select_device()
    dtype = torch.bfloat16 if device in ("mps", "cuda") else torch.float32
    print(
        f"[FlashVSR] {n_total} frames, {len(segments)} scene(s), {len(blocks)} block(s) "
        f"({len(completed_set)} cached, {len(blocks_remaining)} remaining, target {block_sec:g}s/block) | "
        f"{src_w}x{src_h} -> pre {pre_w}x{pre_h} -> 4x {sw}x{sh} (pad {tw}x{th}) -> out {target_w}x{target_h} | "
        f"wb LAB=({da:+.2f}, {db:+.2f}) | stab={stabilize} "
        f"(accel {stab_info['accel_before']:.2f}->{stab_info['accel_after']:.2f}px, zoom={stab_info['crop_zoom']:.3f}) | {device}/{dtype}",
        file=sys.stderr,
        flush=True,
    )

    def _save_cp(sync_lag: int, sync_mae: float, peak_gb: float, infer_total_s: float) -> None:
        pref_b, pref_f, _ = contiguous_completed_prefix(work_dir, blocks, completed_set)
        write_json_atomic(
            cp_path,
            {
                "version": 1,
                "total_frames": n_total,
                "total_blocks": len(blocks),
                "fps": fps,
                "block_sec": float(block_sec),
                "completed_blocks": sorted(completed_set),
                "contiguous_blocks": pref_b,
                "contiguous_frames": pref_f,
                "contiguous_sec": round(pref_f / max(fps, 1.0), 2),
                "sync_best_lag": int(sync_lag),
                "sync_mae_lag0": round(float(sync_mae), 2),
                "peak_mem_gb": round(float(peak_gb), 2),
                "infer_s": round(float(infer_total_s), 2),
            },
        )

    load_s = 0.0
    infer_s = float(existing_cp.get("infer_s", 0.0))
    peak_mem_gb = float(existing_cp.get("peak_mem_gb", 0.0))
    best_lag = int(existing_cp.get("sync_best_lag", 0))
    mae0 = float(existing_cp.get("sync_mae_lag0", 0.0))
    checked_sync = bool(existing_cp.get("completed_blocks"))

    pipe = None
    model_dir: Path | None = None
    prompt_path: Path | None = None

    def _load_pipe():
        nonlocal load_s, model_dir, prompt_path
        t_l0 = time.perf_counter()
        if model_dir is None or prompt_path is None:
            try:
                model_dir, prompt_path = resolve_flashvsr_weights(local_files_only=local_files_only)
            except Exception:
                model_dir, prompt_path = resolve_flashvsr_weights(local_files_only=False)
        p = _init_flashvsr_tiny_long(model_dir, prompt_path, device, dtype)
        dt = time.perf_counter() - t_l0
        load_s += dt
        print(f"[FlashVSR] Model loaded in {dt:.2f}s", file=sys.stderr, flush=True)
        return p

    t_inf0 = time.perf_counter()
    blocks_run_since_load = 0
    try:
        if blocks_remaining:
            if cancel_check and cancel_check():
                raise RevampCancelled("Cancelled before model load")
            pipe = _load_pipe()
            if progress_cb is not None:
                resumed_note = f"Resumed ({len(completed_set)}/{len(blocks)} blocks cached) · " if completed_set else ""
                progress_cb(
                    chunks_done,
                    total_chunks,
                    f"{resumed_note}Block {blocks_remaining[0].index + 1}/{len(blocks)}",
                )

            for blk in blocks_remaining:
                if cancel_check and cancel_check():
                    raise RevampCancelled(f"Cancelled before block {blk.index + 1}/{len(blocks)}")

                # Periodic Metal hygiene on multi-hour MPS runs to prevent allocator fragmentation
                if (
                    recycle_every_blocks > 0
                    and blocks_run_since_load >= recycle_every_blocks
                    and device.startswith("mps")
                ):
                    print(
                        f"[FlashVSR] Recycling MPS pipeline after {blocks_run_since_load} blocks for memory hygiene...",
                        file=sys.stderr,
                        flush=True,
                    )
                    del pipe
                    pipe = None
                    gc.collect()
                    _clear_device_cache(device)
                    pipe = _load_pipe()
                    blocks_run_since_load = 0

                raw_block = _read_video_range_rgb(src_video, blk.infer_start, blk.infer_end)
                mats_slice = warp_mats[blk.infer_start : blk.infer_end] if warp_mats is not None else None
                work_block = _apply_warp_and_wb_block(raw_block, mats_slice, da, db)
                del raw_block

                vid, aligned = _prepare_segment_lq_tensor(
                    work_block, pre_w, pre_h, sw, sh, tw, th, dtype, lead=0
                )
                print(
                    f"[FlashVSR] Block {blk.index + 1}/{len(blocks)} (scene {blk.scene_id + 1}/{len(segments)}): "
                    f"owned {blk.start_frame}..{blk.end_frame - 1} ({blk.owned_frames} f, "
                    f"preroll={blk.preroll}, tail={blk.tail_overlap}, aligned={aligned})",
                    file=sys.stderr,
                    flush=True,
                )

                def _chunk_progress(iterable):
                    nonlocal chunks_done
                    for val in list(iterable):
                        if cancel_check and cancel_check():
                            raise RevampCancelled(
                                f"Cancelled during block {blk.index + 1}/{len(blocks)}"
                            )
                        yield val
                        chunks_done += 1
                        if progress_cb is not None:
                            progress_cb(
                                chunks_done,
                                total_chunks,
                                f"Block {blk.index + 1}/{len(blocks)} · chunk {chunks_done}/{total_chunks}",
                            )

                with torch.no_grad():
                    res = pipe(
                        prompt="",
                        negative_prompt="",
                        cfg_scale=1.0,
                        num_inference_steps=1,
                        seed=seed,
                        tiled=False,
                        progress_bar_cmd=_chunk_progress,
                        LQ_video=vid,
                        num_frames=aligned,
                        height=th,
                        width=tw,
                        is_full_block=False,
                        if_buffer=True,
                        topk_ratio=2.0 * 768 * 1280 / (th * tw),
                        kv_ratio=kv_ratio,
                        local_range=local_range,
                        color_fix=True,
                    )
                if device.startswith("mps"):
                    torch.mps.synchronize()
                elif device.startswith("cuda"):
                    torch.cuda.synchronize()
                peak_mem_gb = max(peak_mem_gb, _device_mem_gb(device))

                v = rearrange(res, "C F H W -> F H W C").float()
                v = v.add_(1.0).mul_(0.5).clamp_(0.0, 1.0)
                total_need = blk.infer_end - blk.infer_start
                n_avail = min(total_need, v.shape[0])
                decoded = np.empty((total_need, target_h, target_w, 3), dtype=np.uint8)
                for k in range(n_avail):
                    fr_u8 = (v[k, :sh, :sw, :].numpy() * 255.0 + 0.5).astype(np.uint8)
                    if (sw, sh) != (target_w, target_h):
                        interp = cv2.INTER_LANCZOS4 if target_w >= sw else cv2.INTER_AREA
                        fr_u8 = cv2.resize(fr_u8, (target_w, target_h), interpolation=interp)
                    decoded[k] = fr_u8
                for k in range(n_avail, total_need):
                    decoded[k] = decoded[n_avail - 1]

                owned = decoded[blk.preroll : blk.preroll + blk.owned_frames].copy()

                # Exact-frame crossfade with previous intra-scene block's saved overlap
                if blk.crossfade_in > 0:
                    prev_ov_path = block_overlap_path(work_dir, blk.index - 1)
                    if prev_ov_path.is_file():
                        prev_ov = np.load(prev_ov_path)
                        cf = min(blk.crossfade_in, len(prev_ov), len(owned))
                        for i in range(cf):
                            alpha = float(i + 1) / float(cf + 1)
                            blended = (1.0 - alpha) * prev_ov[i].astype(np.float32) + alpha * owned[i].astype(np.float32)
                            owned[i] = np.clip(blended + 0.5, 0.0, 255.0).astype(np.uint8)

                # Save trailing exact-frame overlap for next intra-scene block
                if blk.tail_overlap > 0:
                    ov_start = blk.preroll + blk.owned_frames
                    ov_frames = decoded[ov_start : ov_start + blk.tail_overlap].copy()
                    ov_path = block_overlap_path(work_dir, blk.index)
                    ov_path.parent.mkdir(parents=True, exist_ok=True)
                    tmp_ov = ov_path.with_name(ov_path.stem + ".tmp.npy")
                    np.save(tmp_ov, ov_frames)
                    os.replace(tmp_ov, ov_path)

                if not checked_sync:
                    best_lag, mae0 = _verify_sync_lag(
                        work_block[blk.preroll : blk.preroll + blk.owned_frames], owned
                    )
                    checked_sync = True

                # Atomically commit this block's MP4 + checkpoint.json before moving on
                _encode_rgb_frames_mp4(owned, block_video_path(work_dir, blk.index), fps, crf=14, preset="fast")
                completed_set.add(blk.index)
                elapsed_infer = infer_s + (time.perf_counter() - t_inf0)
                _save_cp(best_lag, mae0, peak_mem_gb, elapsed_infer)

                # Free old overlap file once consumed
                if blk.crossfade_in > 0:
                    block_overlap_path(work_dir, blk.index - 1).unlink(missing_ok=True)

                if on_block_done is not None:
                    pref_b, pref_f, _ = contiguous_completed_prefix(work_dir, blocks, completed_set)
                    on_block_done(pref_b, len(blocks), pref_f, n_total)

                del vid, res, v, decoded, owned, work_block
                blocks_run_since_load += 1
                gc.collect()
                _clear_device_cache(device)
    finally:
        if pipe is not None:
            del pipe
        gc.collect()
        _clear_device_cache(device)

    infer_s = infer_s + (time.perf_counter() - t_inf0)
    print(
        f"[FlashVSR] All {len(blocks)} block(s) done in {infer_s:.2f}s ({infer_s / n_total:.2f} s/frame), "
        f"peak_mem={peak_mem_gb:.2f} GB, sync_lag={best_lag:+d} (MAE@0={mae0:.2f})",
        file=sys.stderr,
        flush=True,
    )

    t_enc0 = time.perf_counter()
    pref_b, pref_f, block_paths = contiguous_completed_prefix(work_dir, blocks, completed_set)
    if pref_b != len(blocks):
        raise RuntimeError(f"Expected {len(blocks)} completed blocks, found {pref_b}")
    concat_block_videos(block_paths, out_video)
    encode_s = time.perf_counter() - t_enc0

    if ephemeral_cp:
        import shutil
        shutil.rmtree(work_dir, ignore_errors=True)

    return FlashVSRStats(
        frames=n_total,
        scenes=len(segments),
        pre_size=(pre_w, pre_h),
        flash_size=(sw, sh),
        padded_size=(tw, th),
        out_size=(target_w, target_h),
        wb_shift_lab=(da, db),
        stabilized=stabilize,
        stabilize_accel_before=stab_info["accel_before"],
        stabilize_accel_after=stab_info["accel_after"],
        stabilize_crop_zoom=stab_info["crop_zoom"],
        load_s=round(load_s, 2),
        infer_s=round(infer_s, 2),
        encode_s=round(encode_s, 2),
        s_per_frame=round(infer_s / n_total, 3),
        peak_mem_gb=round(peak_mem_gb, 2),
        sync_best_lag=best_lag,
        sync_mae_lag0=round(mae0, 2),
    )


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Run FlashVSR v1.1 streaming non-face restoration.")
    parser.add_argument("--src", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--timeline", type=Path, default=None)
    parser.add_argument("--out-width", type=int, default=1568)
    parser.add_argument("--out-height", type=int, default=1216)
    parser.add_argument("--fps", type=float, default=25.0)
    parser.add_argument("--max-target-w", type=int, default=1536)
    parser.add_argument("--max-target-h", type=int, default=1152)
    parser.add_argument("--no-wb", action="store_true")
    parser.add_argument("--no-stabilize", action="store_true")
    parser.add_argument("--stabilize-sigma", type=float, default=4.5)
    parser.add_argument("--stats-json", type=Path, default=None)
    args = parser.parse_args()

    sids = None
    if args.timeline and args.timeline.exists():
        tl = json.loads(args.timeline.read_text())
        if "scene_ids" in tl:
            sids = tl["scene_ids"]
        elif "frames" in tl and tl["frames"] and "scene_id" in tl["frames"][0]:
            sids = [int(f["scene_id"]) for f in tl["frames"]]

    stats = restore_nonface_flashvsr(
        args.src,
        args.out,
        scene_ids=sids,
        out_size=(args.out_width, args.out_height),
        fps=args.fps,
        max_target_w=args.max_target_w,
        max_target_h=args.max_target_h,
        white_balance=not args.no_wb,
        stabilize=not args.no_stabilize,
        stabilize_sigma=args.stabilize_sigma,
    )
    print("FlashVSRStats:", json.dumps(stats.__dict__, indent=2), flush=True)
    if args.stats_json:
        args.stats_json.write_text(json.dumps(stats.__dict__, indent=2))
