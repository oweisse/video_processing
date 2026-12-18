"""Fast, VHS-friendly scene-change detection for source videos.

Streams tiny RGB frames (64x48 @ 10 fps) from the editing proxy (when present) or
original video via a single ffmpeg pipe and detects persistent visual scene cuts in
pure NumPy (no ML/GPU needed; ~4-10 s for a 30-minute video on Apple Silicon).

Design for home videos / VHS tapes:
- Combines 6x6x6 RGB color histogram distance (invariant to handheld shake & panning)
  with mean-centered 8x6 spatial layout change (catches angle cuts in the same room).
- Rejects transient 1-3 frame camera flashes and VHS tracking glitches by checking
  that the post-cut window stays genuinely different from the pre-cut window.
- Subtracts local motion baseline so fast pans/dances do not spam false cuts.
- Stores a confidence score per candidate cut so the GUI can adjust sensitivity
  instantaneously without re-running detection.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Callable, Optional

import numpy as np

from . import procs

SCENES_VERSION = 1
SAMPLE_FPS = 10.0
FRAME_W = 64
FRAME_H = 48
HIST_BINS = 6          # 6x6x6 = 216 color bins
GRID_W = 8             # 8x6 spatial blocks
GRID_H = 6
MIN_GAP_SEC = 1.5      # minimum spacing between suggested scene cuts
MIN_STORE_SCORE = 0.18 # floor stored in cache; GUI filters at 0.20 / 0.34 / 0.52


def _extract_frame_features(rgb_batch: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Compute (histograms[N, 216], spatial_grids[N, 144]) for a batch of (N, H, W, 3) uint8 RGB."""
    n = rgb_batch.shape[0]
    if n == 0:
        return np.zeros((0, HIST_BINS ** 3), dtype=np.float32), np.zeros((0, GRID_H * GRID_W * 3), dtype=np.float32)

    # 1) 6x6x6 quantized RGB histogram per frame, L1-normalized
    q = (rgb_batch.astype(np.int32) * HIST_BINS) >> 8
    idx = q[..., 0] * (HIST_BINS * HIST_BINS) + q[..., 1] * HIST_BINS + q[..., 2]
    idx_flat = idx.reshape(n, -1)
    bins = HIST_BINS ** 3
    # Vectorized per-frame bincount via row offsets
    offsets = (np.arange(n, dtype=np.int32) * bins)[:, None]
    counts = np.bincount((idx_flat + offsets).ravel(), minlength=n * bins).reshape(n, bins)
    hists = counts.astype(np.float32) / float(rgb_batch.shape[1] * rgb_batch.shape[2])

    # 2) 8x6 spatial block averages, zero-mean per frame/channel to resist exposure flicker
    bh = rgb_batch.shape[1] // GRID_H
    bw = rgb_batch.shape[2] // GRID_W
    grid = rgb_batch[:, : bh * GRID_H, : bw * GRID_W, :].reshape(n, GRID_H, bh, GRID_W, bw, 3).mean(axis=(2, 4))
    # Subtract per-frame global RGB mean (retaining half of global mean so fade-to-black still registers)
    frame_mean = grid.mean(axis=(1, 2), keepdims=True)
    grid_norm = (grid - 0.65 * frame_mean).reshape(n, -1).astype(np.float32) / 255.0
    return hists, grid_norm


def detect_cuts_from_features(
    hists: np.ndarray,
    grids: np.ndarray,
    *,
    fps: float = SAMPLE_FPS,
    min_gap_sec: float = MIN_GAP_SEC,
    min_score: float = MIN_STORE_SCORE,
) -> list[dict]:
    """Detect scene cuts from per-frame (hists, grids) arrays. Pure NumPy, deterministic."""
    n = int(hists.shape[0])
    if n < 6:
        return []

    # Immediate step distance d[t] = change between frame t-1 and frame t
    d_hist = 0.5 * np.abs(hists[1:] - hists[:-1]).sum(axis=1)
    d_grid = np.abs(grids[1:] - grids[:-1]).mean(axis=1) * 2.5
    d_step = np.empty(n, dtype=np.float32)
    d_step[0] = 0.0
    d_step[1:] = 0.65 * d_hist + 0.35 * np.clip(d_grid, 0.0, 1.5)

    # Multi-frame step (catches 2-4 frame dissolves / fades over 0.3 s)
    lag = max(2, int(round(0.3 * fps)))
    d_dissolve = np.zeros(n, dtype=np.float32)
    if n > lag:
        dh_l = 0.5 * np.abs(hists[lag:] - hists[:-lag]).sum(axis=1)
        dg_l = np.abs(grids[lag:] - grids[:-lag]).mean(axis=1) * 2.5
        d_dissolve[lag:] = 0.65 * dh_l + 0.35 * np.clip(dg_l, 0.0, 1.5)

    # Local motion baseline via sliding percentile (~median) over ±2.5 s window
    half_win = max(5, int(round(2.5 * fps)))
    baseline = np.zeros(n, dtype=np.float32)
    # Fast strided median approximation (step 2 frames, linear interp) keeps 30 min under 25 ms
    sample_idx = np.arange(0, n, 2)
    sample_med = np.empty(len(sample_idx), dtype=np.float32)
    for k, i in enumerate(sample_idx):
        lo = max(1, i - half_win)
        hi = min(n, i + half_win + 1)
        sample_med[k] = float(np.median(d_step[lo:hi]))
    baseline = np.interp(np.arange(n), sample_idx, sample_med).astype(np.float32)

    # Prefix sums for O(1) pre/post window averages (flash & VHS glitch rejection)
    h_cs = np.vstack([np.zeros((1, hists.shape[1]), dtype=np.float32), np.cumsum(hists, axis=0)])
    g_cs = np.vstack([np.zeros((1, grids.shape[1]), dtype=np.float32), np.cumsum(grids, axis=0)])

    def win_mean(cs: np.ndarray, a: int, b: int) -> np.ndarray:
        return (cs[b] - cs[a]) / float(max(1, b - a))

    # Candidate frames: sharp spike OR dissolve spike above baseline
    raw_signal = np.maximum(d_step, 0.72 * d_dissolve)
    prominence = raw_signal - baseline
    # Skip first/last 0.5 s of video to avoid black-lead-in / tail artifacts
    edge = max(2, int(round(0.5 * fps)))
    cand_indices = np.where((prominence >= 0.09) & (raw_signal >= 0.14))[0]
    cand_indices = cand_indices[(cand_indices >= edge) & (cand_indices <= n - edge - 1)]

    if len(cand_indices) == 0:
        return []

    win_k = max(2, int(round(0.4 * fps)))  # 0.4 s stable window on each side of cut
    scored: list[tuple[int, float]] = []
    for t in cand_indices:
        t_int = int(t)
        # Pre window: [t - win_k, t)
        pre_a = max(0, t_int - win_k)
        pre_b = t_int
        # Post window: skip 1 frame after t (in case of 1-frame flash/head-switch) -> [t+1, t+1+win_k)
        # Also check immediate post [t, t+win_k) and take minimum so a single glitch frame at t fails persistence!
        post1_a = t_int
        post1_b = min(n, t_int + win_k)
        post2_a = min(n - 1, t_int + 1)
        post2_b = min(n, t_int + 1 + win_k)
        if pre_b <= pre_a or post2_b <= post2_a:
            continue

        # Symmetric flash / VHS-glitch rejection:
        # Compare pre-cut vs post-cut windows shifted by +1/+2 frames AND -2 frames so NEITHER
        # the flash onset NOR the flash recovery (when the flash contaminates `pre`) triggers a cut!
        def window_dist(a1: int, b1: int, a2: int, b2: int) -> float:
            mh1, mg1 = win_mean(h_cs, a1, b1), win_mean(g_cs, a1, b1)
            mh2, mg2 = win_mean(h_cs, a2, b2), win_mean(g_cs, a2, b2)
            return 0.65 * float(0.5 * np.abs(mh2 - mh1).sum()) + 0.35 * float(min(1.5, np.abs(mg2 - mg1).mean() * 2.5))

        d_persist = window_dist(pre_a, pre_b, post2_a, post2_b)

        # Shifted post (+2 frames): rejects 2-frame flash onset at `t`
        post3_a = min(n - 1, t_int + 2)
        post3_b = min(n, t_int + 2 + win_k)
        if post3_b > post3_a:
            d_persist = min(d_persist, window_dist(pre_a, pre_b, post3_a, post3_b))

        # Shifted pre (-2 and -(lag+1) frames): rejects flash recovery & lag-shadow echoes
        for back in (2, lag + 1):
            pre_back_b = max(1, t_int - back)
            pre_back_a = max(0, pre_back_b - win_k)
            if pre_back_b > pre_back_a:
                d_persist = min(d_persist, window_dist(pre_back_a, pre_back_b, post1_a, post1_b))
                d_persist = min(d_persist, window_dist(pre_back_a, pre_back_b, post2_a, post2_b))

        # Reject transient flashes/glitches: if post-cut returns close to pre-cut
        if d_persist < 0.14 or d_persist < 0.42 * float(raw_signal[t_int]):
            continue

        # Also reject gradual continuous motion where pre-to-post window barely exceeds normal motion
        post_internal = float(np.median(d_step[post1_a:post1_b])) if post1_b > post1_a else 0.0
        local_noise = max(float(baseline[t_int]), post_internal)
        net_persist = d_persist - 0.85 * local_noise
        if net_persist < 0.10:
            continue

        # Calibrated confidence score in [0, 1]:
        # ~0.20 = subtle cut / angle change, ~0.40 = clear cut, ~0.70+ = major location/lighting cut
        score = float(np.clip(0.55 * (net_persist / 0.45) + 0.45 * (float(prominence[t_int]) / 0.42), 0.0, 1.0))
        if score >= min_score:
            scored.append((t_int, score))

    if not scored:
        return []

    # Greedy non-maximum suppression: highest-confidence peaks win within min_gap_sec
    gap_frames = max(1, int(round(min_gap_sec * fps)))
    scored.sort(key=lambda x: -x[1])
    kept: list[tuple[int, float]] = []
    for t_int, sc in scored:
        if all(abs(t_int - kt) >= gap_frames for kt, _ in kept):
            kept.append((t_int, sc))

    kept.sort(key=lambda x: x[0])
    return [{"t": round(t_int / fps, 2), "score": round(sc, 3)} for t_int, sc in kept]


def detect_scenes(
    video_path: Path | str,
    *,
    duration: Optional[float] = None,
    sample_fps: float = SAMPLE_FPS,
    progress_cb: Optional[Callable[[float], None]] = None,
) -> dict:
    """Stream downscaled RGB frames from `video_path` via ffmpeg and return scene-cut payload."""
    video_path = Path(video_path)
    cmd = [
        "ffmpeg", "-v", "error",
        "-i", str(video_path),
        "-map", "0:v:0",
        "-vf", f"fps={sample_fps:g},scale={FRAME_W}:{FRAME_H}:flags=fast_bilinear",
        "-pix_fmt", "rgb24",
        "-f", "rawvideo",
        "-",
    ]
    frame_bytes = FRAME_W * FRAME_H * 3
    batch_frames = 100  # 10 s per batch -> ~0.9 MB chunk
    batch_bytes = frame_bytes * batch_frames

    proc = procs.popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    hist_chunks: list[np.ndarray] = []
    grid_chunks: list[np.ndarray] = []
    carry = b""
    total_frames = 0
    try:
        assert proc.stdout is not None
        while True:
            chunk = proc.stdout.read(batch_bytes)
            if not chunk:
                break
            data = carry + chunk
            n_full = len(data) // frame_bytes
            if n_full > 0:
                usable = n_full * frame_bytes
                arr = np.frombuffer(data[:usable], dtype=np.uint8).reshape(n_full, FRAME_H, FRAME_W, 3)
                h, g = _extract_frame_features(arr)
                hist_chunks.append(h)
                grid_chunks.append(g)
                total_frames += n_full
                if progress_cb is not None:
                    progress_cb(total_frames / sample_fps)
                carry = data[usable:]
            else:
                carry = data
        err = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
        proc.wait()
    finally:
        procs.terminate(proc)

    if proc.returncode not in (0, None):
        raise RuntimeError(f"ffmpeg could not scan scenes of {video_path}: {err.strip()[-200:]}")

    if hist_chunks:
        all_h = np.concatenate(hist_chunks, axis=0)
        all_g = np.concatenate(grid_chunks, axis=0)
    else:
        all_h = np.zeros((0, HIST_BINS ** 3), dtype=np.float32)
        all_g = np.zeros((0, GRID_H * GRID_W * 3), dtype=np.float32)

    cuts = detect_cuts_from_features(all_h, all_g, fps=sample_fps)
    dur_val = round(float(duration), 2) if duration else round(total_frames / sample_fps, 2)
    return {
        "version": SCENES_VERSION,
        "sample_fps": sample_fps,
        "duration_sec": dur_val,
        "frames_scanned": total_frames,
        "cuts": cuts,
    }


def write_scenes_file(out_path: Path | str, payload: dict) -> None:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(out_path.name + ".partial")
    tmp.write_text(json.dumps(payload, separators=(",", ":")) + "\n", encoding="utf-8")
    os.replace(tmp, out_path)


def read_scenes_file(path: Path | str) -> Optional[dict]:
    p = Path(path)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("cuts"), list):
            return data
    except (OSError, ValueError):
        pass
    return None
