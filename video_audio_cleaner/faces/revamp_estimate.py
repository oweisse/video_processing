"""Pure-Python time, frame, and memory estimator for FlashVSR v1.1 video revamp.

Imported by the GUI server (which runs outside the `.venvs/faces` PyTorch venv),
so this module intentionally has zero ML dependencies.
"""
from __future__ import annotations

import math

from .revamp_checkpoint import (
    DEFAULT_BLOCK_SEC,
    MAX_BLOCK_SEC,
    MIN_BLOCK_SEC,
    estimate_required_disk_gb,
)

PRESETS: dict[str, dict] = {
    "hq": {
        "label": "High Quality",
        "description": "Sharpest textures (up to 1568×1216) — best for clothes, veil, hands, and close-ups",
        "max_target_w": 1536,
        "max_target_h": 1152,
        "s_per_frame": 1.82,
        "memory_gb": 20.5,
    },
    "fast": {
        "label": "Fast",
        "description": "About 2× faster (up to 1152×896) — great for longer stretches or quick previews",
        "max_target_w": 1152,
        "max_target_h": 896,
        "s_per_frame": 0.96,
        "memory_gb": 16.0,
    },
}


def format_eta(seconds: float) -> str:
    sec = max(1, int(round(seconds)))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"~{h} h {m} min" if m else f"~{h} h"
    if m >= 10:
        return f"~{m} min"
    if m:
        return f"~{m} min {s:02d} s" if s else f"~{m} min"
    return f"~{s} s"


def estimate_revamp(
    duration_sec: float,
    *,
    fps: float | None = None,
    preset: str = "hq",
    source_kind: str | None = None,
    block_sec: float = DEFAULT_BLOCK_SEC,
    include_faces: bool = False,
) -> dict:
    """Estimate unique frame count, total runtime, checkpoints, disk, and memory for a video revamp run."""
    cfg = PRESETS.get(preset) or PRESETS["hq"]
    dur = max(0.5, float(duration_sec))
    bsec = max(MIN_BLOCK_SEC, min(MAX_BLOCK_SEC, float(block_sec)))
    src_fps = float(fps) if fps and fps > 1.0 else 25.0
    # Digitized PAL-in-NTSC VHS tapes (29.97/30 fps) decimate cleanly to 25 unique fps.
    if source_kind == "tape" and 28.5 <= src_fps <= 31.0:
        eff_fps = 25.0
    elif 28.5 <= src_fps <= 31.0:
        eff_fps = 25.0
    else:
        eff_fps = min(src_fps, 30.0)

    est_frames = max(1, int(math.ceil(dur * eff_fps)))
    est_blocks = 1 if dur <= bsec * 1.25 else max(2, int(math.ceil(dur / bsec)))
    # Intra-scene block boundaries add ~1.28 s preroll context on continuous shots; estimate ~6% average overhead
    overlap_frames = max(0, est_blocks - 1) * int(round(eff_fps * 0.8))
    # Measured M5 Pro breakdown: Stage 1 (~0.5 s/s with write_2x=False) + model load (4.5 s) + FlashVSR + mux
    stage1_sec = dur * 0.6 + 2.0
    load_sec = 4.5
    infer_sec = (est_frames + overlap_frames) * cfg["s_per_frame"]
    encode_sec = dur * 0.4 + 3.0
    # Optional combined photo-anchored face pass (~1.9 s/s analyze + ~10.5 s/s MPS batched restore w/ ~1.5 faces/frame)
    face_sec = (dur * 12.4 + 10.0) if include_faces else 0.0
    total_sec = stage1_sec + load_sec + infer_sec + encode_sec + face_sec

    return {
        "preset": preset if preset in PRESETS else "hq",
        "preset_label": cfg["label"],
        "duration_sec": round(dur, 2),
        "est_fps": round(eff_fps, 2),
        "est_frames": est_frames,
        "s_per_frame": cfg["s_per_frame"],
        "est_seconds": int(round(total_sec)),
        "est_label": format_eta(total_sec),
        "face_est_seconds": int(round(face_sec)),
        "face_est_label": format_eta(face_sec) if include_faces else None,
        "include_faces": bool(include_faces),
        "memory_gb": cfg["memory_gb"],
        "max_target_w": cfg["max_target_w"],
        "max_target_h": cfg["max_target_h"],
        "block_sec": round(bsec, 1),
        "est_blocks": est_blocks,
        "est_disk_gb": estimate_required_disk_gb(dur, preset if preset in PRESETS else "hq"),
    }
