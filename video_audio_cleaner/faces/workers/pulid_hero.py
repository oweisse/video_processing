"""Color-adapted PuLID-FLUX hero keyframe redraw helper.

Reuses the isolated 2-process PuLID-FLUX + jasperai/Flux.1-dev-Controlnet-Upscaler runner
from /Users/ofir/.cache/colorize/pulid (set up by colorize_pictures_v2) under our swap guard,
keeping full RGB color (matched via clamped LAB) instead of B&W luma-only paste.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Optional

import cv2
import numpy as np

from ..color import match_lab_clamped
from .guard import DEFAULT_SWAP_LIMIT_GB, pulid_root, run_guarded

COLORIZE_RUNNER = Path("/Users/ofir/git/colorize_pictures_v2/colorize/faceref/runner.py")
COLOR_PROMPT = (
    "a natural color photograph of a person at a 1970s wedding, authentic realistic face, "
    "natural warm indoor lighting, soft vintage film texture, natural skin tone"
)


def redraw_hero_keyframe(
    frame_rgb: np.ndarray,
    bbox: list[float],
    ref_still_rgb: np.ndarray,
    ref_bbox: list[float],
    *,
    seed: int = 42,
    strength: float = 0.72,
    id_weight: float = 0.90,
    cn_scale: float = 0.65,
    size: int = 1024,
    steps: int = 20,
    swap_limit_gb: float = DEFAULT_SWAP_LIMIT_GB,
) -> tuple[np.ndarray, dict]:
    """Redraw one hero close-up face keyframe in color using PuLID-FLUX + ControlNet."""
    root = pulid_root()
    if root is None or not COLORIZE_RUNNER.exists():
        raise RuntimeError("PuLID environment not available at ~/.cache/colorize/pulid")

    def _head_box(bb: list[float], shape: tuple[int, ...], margin: float) -> tuple[int, int, int]:
        h, w = shape[:2]
        x1, y1, x2, y2 = bb
        fw, fh = x2 - x1, y2 - y1
        side = int(round(max(fw, fh) * margin))
        side = max(32, min(side, h, w))
        cx, cy = 0.5 * (x1 + x2), 0.5 * (y1 + y2) + 0.05 * fh
        x0 = int(round(min(max(cx - side / 2.0, 0), w - side)))
        y0 = int(round(min(max(cy - side / 2.0, 0), h - side)))
        return x0, y0, side

    def _crop(rgb: np.ndarray, box: tuple[int, int, int], sz: int) -> np.ndarray:
        x0, y0, side = box
        c = rgb[y0 : y0 + side, x0 : x0 + side]
        return cv2.resize(c, (sz, sz), interpolation=cv2.INTER_CUBIC if side < sz else cv2.INTER_AREA)

    box = _head_box(bbox, frame_rgb.shape, 2.5)
    rbox = _head_box(ref_bbox, ref_still_rgb.shape, 2.3)
    head = _crop(frame_rgb, box, size)
    ref_c = _crop(ref_still_rgb, rbox, 768)

    # Soft elliptical head mask in `size` space
    x0, y0, side = box
    k = size / float(side)
    fx, fy = (bbox[0] - x0) * k, (bbox[1] - y0) * k
    fw, fh = (bbox[2] - bbox[0]) * k, (bbox[3] - bbox[1]) * k
    mask = np.zeros((size, size), dtype=np.uint8)
    cv2.ellipse(
        mask,
        (int(fx + fw * 0.5), int(fy + fh * 0.42)),
        (int(0.75 * fw), int(0.80 * fh)),
        0, 0, 360, 255, -1,
    )

    t0 = time.time()
    env = {
        "PYTHONPATH": str(root / "repo"),
        "PYTORCH_ENABLE_MPS_FALLBACK": "1",
        "PYTORCH_MPS_HIGH_WATERMARK_RATIO": "0.9",
        "PYTORCH_MPS_LOW_WATERMARK_RATIO": "0.75",
    }
    py = str(root / "venv" / "bin" / "python")
    with tempfile.TemporaryDirectory(prefix="vac-pulid-") as tmp:
        d = Path(tmp)
        cv2.imwrite(str(d / "head.png"), cv2.cvtColor(head, cv2.COLOR_RGB2BGR))
        cv2.imwrite(str(d / "mask.png"), mask)
        cv2.imwrite(str(d / "ref.png"), cv2.cvtColor(ref_c, cv2.COLOR_RGB2BGR))
        job = {
            "size": size,
            "steps": steps,
            "guidance": 3.5,
            "mask_feather": 28,
            "prompt": COLOR_PROMPT,
            "runs": [{"seed": int(seed), "strength": strength, "id_weight": id_weight, "cn_scale": cn_scale}],
        }
        (d / "job.json").write_text(json.dumps(job), encoding="utf-8")
        peak1 = run_guarded([py, str(COLORIZE_RUNNER), "embed", str(d)], cwd=root / "repo", env=env, log_path=d / "embed.log", swap_limit_gb=swap_limit_gb)
        peak2 = run_guarded([py, str(COLORIZE_RUNNER), "generate", str(d)], cwd=root / "repo", env=env, log_path=d / "generate.log", swap_limit_gb=swap_limit_gb)
        cand = cv2.cvtColor(cv2.imread(str(d / "cand_0.png")), cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0

    # Color-preserving blend (clamped LAB match + feathered ellipse paste back)
    soft = cv2.GaussianBlur(mask.astype(np.float32) / 255.0, (0, 0), 24.0)
    soft[soft < 0.004] = 0.0
    head_f = head.astype(np.float32) / 255.0
    matched = match_lab_clamped(cand, head_f, soft, std_clamp=(0.75, 1.35), luma_lock_sigma=48.0)

    out = frame_rgb.astype(np.float32) / 255.0
    m_side = cv2.resize(matched, (side, side), interpolation=cv2.INTER_AREA if side < size else cv2.INTER_CUBIC)
    w_side = cv2.resize(soft, (side, side), interpolation=cv2.INTER_LINEAR)[..., None]
    region = out[y0 : y0 + side, x0 : x0 + side]
    out[y0 : y0 + side, x0 : x0 + side] = np.clip(region * (1.0 - w_side) + m_side * w_side, 0.0, 1.0)
    meta = {
        "seconds": round(time.time() - t0, 1),
        "peak_swap_delta_mb": round(max(peak1, peak2), 1),
        "head_box": list(box),
        "strength": strength,
        "id_weight": id_weight,
        "cn_scale": cn_scale,
    }
    return (out * 255.0 + 0.5).astype(np.uint8), meta
