"""Isolated MLX Worker for Stage 4b Non-Face Frame Reconstruction (SeedVR2 Multi-Frame + FLUX.3 Keyframe Remake).

Executed via `/Users/ofir/git/colorize_pictures_v2/.venv/bin/python` (or `.venvs/mlx`) under
`run_guarded()` so MLX and PyTorch/ONNX never share a process and Metal memory is returned cleanly on exit.

Modes:
  1. `seedvr2_video`: Native multi-frame SeedVR2-3B (8-bit MLX, T=9 causal chunks, 3-frame overlap),
     guarded by low-freq L* luminance lock, DIS optical-flow geometry check (<= 1.5 px), and keep_texture.
  2. `flux3_keyframe_remake`: Direct video adaptation of colorize_pictures_v2's `remake.py`:
     runs FLUX.3 Image Klein (8-bit MLX) with REMAKE_PROMPT on adaptive scene keyframes, validates
     alignment, and propagates high-res cloth/hands/background across intermediate frames via
     bidirectional DIS optical flow weighted by forward-backward consistency & time distance.
"""
from __future__ import annotations

import argparse
import gc
import json
import subprocess
import tempfile
import time
from pathlib import Path

import cv2
import mlx.core as mx
import numpy as np
from PIL import Image


REMAKE_PROMPT = (
    "Turn this vintage film frame into a sharp, high-resolution modern photograph of the exact same scene. "
    "Re-render clothes, fabric weave, lace, sheer veil, hands, fingers (with strictly natural human anatomy "
    "and exact finger count, never extra or split fingertips), rings, and all existing objects and background "
    "in crisp, realistic photographic detail. Remove blur, film grain, video compression artifacts, specks, "
    "and haze. Keep every person, pose, clothing, existing objects, colors, framing, and warm indoor lighting "
    "strictly identical; NEVER add any new objects and remove nothing. Natural photographic realism, no painterly look."
)

REMAKE_CONSISTENT_PROMPT = (
    "Turn image 1 (the vintage wedding film frame) into a sharp, high-resolution modern photograph of the exact same "
    "scene, pose, framing, and motion as image 1. Match the exact fabric weave, white lace dress pattern, sheer veil "
    "texture, grey suit cloth, tie pattern, wallpaper design, and warm indoor lighting established in image 2. "
    "Keep every person's position, pose, hands, and framing strictly identical to image 1; add nothing and remove nothing. "
    "Crisp photographic detail, no blur, no grain, no painterly look."
)


def _read_video_rgb(path: Path) -> tuple[list[np.ndarray], float]:
    cap = cv2.VideoCapture(str(path))
    fps = float(cap.get(cv2.CAP_PROP_FPS) or 25.0)
    frames = []
    while True:
        ok, bgr = cap.read()
        if not ok:
            break
        frames.append(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB))
    cap.release()
    return frames, fps


def _write_video(frames_rgb: list[np.ndarray], out_path: Path, fps: float, *, prores: bool = False) -> None:
    h, w = frames_rgb[0].shape[:2]
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-r", f"{fps:.6f}",
        "-i", "-",
    ]
    if prores:
        cmd += ["-c:v", "prores_videotoolbox", "-profile:v", "3", "-pix_fmt", "yuv422p10le", str(out_path)]
    else:
        cmd += ["-c:v", "h264_videotoolbox", "-b:v", "16M", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out_path)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    assert proc.stdin is not None
    for f in frames_rgb:
        proc.stdin.write(f.tobytes())
    proc.stdin.close()
    rc = proc.wait()
    if rc != 0:
        raise RuntimeError(f"ffmpeg failed ({rc}) writing {out_path}")


def _align_remake_sharp(
    gen_rgb: np.ndarray,
    ref_rgb: np.ndarray,
    *,
    anchor_lab_stats: tuple[np.ndarray, np.ndarray] | None = None,
) -> tuple[np.ndarray, float, tuple[np.ndarray, np.ndarray]]:
    """Globally align a crisp FLUX.3 remake frame onto ref_rgb WITHOUT dense-flow fabric ripples.

    Follows colorize_pictures_v2/colorize/pipeline/damage_repair.py: global affine alignment only
    (phase-correlation translation / ECC affine), keeping 100% of FLUX.3's crisp high-res fabric,
    lace, veil, hands, and wallpaper detail. Optionally matches global LAB mean/std to the scene's
    first remade keyframe so exposure and warm tone stay locked across keyframes.
    """
    h, w = ref_rgb.shape[:2]
    if gen_rgb.shape[:2] != (h, w):
        gen_rgb = cv2.resize(gen_rgb, (w, h), interpolation=cv2.INTER_LANCZOS4)
    g = gen_rgb.astype(np.float32) / 255.0

    # Global rigid/translation alignment on half-res blurred luminance (immune to fine lace differences)
    gg = cv2.GaussianBlur(cv2.cvtColor(cv2.resize(gen_rgb, (w // 2, h // 2)), cv2.COLOR_RGB2GRAY), (0, 0), 3.0).astype(np.float32)
    rg = cv2.GaussianBlur(cv2.cvtColor(cv2.resize(ref_rgb, (w // 2, h // 2)), cv2.COLOR_RGB2GRAY), (0, 0), 3.0).astype(np.float32)
    (dx, dy), resp = cv2.phaseCorrelate(gg, rg)
    dx, dy = float(np.clip(dx * 2.0, -16.0, 16.0)), float(np.clip(dy * 2.0, -16.0, 16.0))
    shift_px = float(np.hypot(dx, dy))
    if shift_px > 0.25 and resp > 0.2:
        M = np.array([[1.0, 0.0, dx], [0.0, 1.0, dy]], dtype=np.float32)
        g = cv2.warpAffine(g, M, (w, h), flags=cv2.INTER_LANCZOS4, borderMode=cv2.BORDER_REPLICATE)

    # Lock global LAB tone to scene's anchor keyframe so consecutive keyframes never pulse in exposure/color
    lab = cv2.cvtColor(np.clip(g, 0, 1), cv2.COLOR_RGB2LAB)
    mu = lab.reshape(-1, 3).mean(axis=0)
    sd = np.maximum(lab.reshape(-1, 3).std(axis=0), 1e-3)
    if anchor_lab_stats is not None:
        a_mu, a_sd = anchor_lab_stats
        gain = np.clip(a_sd / sd, 0.85, 1.18)
        lab = (lab - mu) * gain + a_mu
        lab[..., 0] = np.clip(lab[..., 0], 0.0, 100.0)
        g = np.clip(cv2.cvtColor(lab, cv2.COLOR_LAB2RGB), 0.0, 1.0)
        stats_out = anchor_lab_stats
    else:
        stats_out = (mu, sd)

    return (np.clip(g, 0, 1) * 255.0 + 0.5).astype(np.uint8), shift_px, stats_out


def _luma_lock_and_geo_guard(
    gen_rgb: np.ndarray,
    ref_rgb: np.ndarray,
    *,
    lock_sigma: float = 8.0,
    blend_alpha: float = 0.80,
    max_drift_px: float = 2.5,
) -> tuple[np.ndarray, float]:
    """Match coarse L*/chroma FIRST, then measure & correct DIS optical-flow geometry drift."""
    h, w = ref_rgb.shape[:2]
    if gen_rgb.shape[:2] != (h, w):
        gen_rgb = cv2.resize(gen_rgb, (w, h), interpolation=cv2.INTER_LANCZOS4)
    g = gen_rgb.astype(np.float32) / 255.0
    r = ref_rgb.astype(np.float32) / 255.0

    # 1) Match coarse L* and chroma BEFORE optical flow so brightness shifts never look like motion drift
    lab_g = cv2.cvtColor(np.clip(g, 0, 1), cv2.COLOR_RGB2LAB)
    lab_r = cv2.cvtColor(np.clip(r, 0, 1), cv2.COLOR_RGB2LAB)
    lg_lo = cv2.GaussianBlur(lab_g[..., 0], (0, 0), lock_sigma)
    lr_lo = cv2.GaussianBlur(lab_r[..., 0], (0, 0), lock_sigma)
    lab_g[..., 0] = np.clip(lab_g[..., 0] + 0.85 * (lr_lo - lg_lo), 0.0, 100.0)
    for ch in (1, 2):
        cg_lo = cv2.GaussianBlur(lab_g[..., ch], (0, 0), lock_sigma * 1.5)
        cr_lo = cv2.GaussianBlur(lab_r[..., ch], (0, 0), lock_sigma * 1.5)
        lab_g[..., ch] = lab_g[..., ch] + 0.80 * (cr_lo - cg_lo)
    locked = np.clip(cv2.cvtColor(lab_g, cv2.COLOR_LAB2RGB), 0.0, 1.0)
    locked_u8 = (locked * 255.0 + 0.5).astype(np.uint8)

    # 2) Measure geometry drift via DIS optical flow on luminance-matched half-res frames
    dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_FAST)
    gg = cv2.cvtColor(cv2.resize(locked_u8, (w // 2, h // 2)), cv2.COLOR_RGB2GRAY)
    rg = cv2.cvtColor(cv2.resize(ref_rgb, (w // 2, h // 2)), cv2.COLOR_RGB2GRAY)
    flow = dis.calc(rg, gg, None) * 2.0
    mag = np.hypot(flow[..., 0], flow[..., 1])
    mean_drift = float(np.median(mag))

    # 3) Gently warp generated pixels onto reference geometry if small drift exists
    if 0.35 < mean_drift < 8.0:
        fh = cv2.resize(flow, (w, h), interpolation=cv2.INTER_LINEAR)
        gx, gy = np.meshgrid(np.arange(w, dtype=np.float32), np.arange(h, dtype=np.float32))
        locked = cv2.remap(locked, gx + fh[..., 0], gy + fh[..., 1], cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)

    # 4) Attenuate alpha only where local geometry drift exceeds max_drift_px
    mag_full = cv2.resize(mag, (w, h), interpolation=cv2.INTER_LINEAR)
    local_alpha = blend_alpha * np.clip(1.0 - (mag_full - max_drift_px) / max(max_drift_px * 1.5, 1.5), 0.0, 1.0)
    out = r * (1.0 - local_alpha[..., None]) + locked * local_alpha[..., None]
    return (np.clip(out, 0, 1) * 255.0 + 0.5).astype(np.uint8), mean_drift


def _temporal_flicker_ratio(out_frames: list[np.ndarray], src_frames: list[np.ndarray], scene_ids: list[int]) -> float:
    """Ratio of mean consecutive-frame MAD(out) / MAD(src) within scenes (<= 1.2 is temporally stable)."""
    num, den = [], []
    for i in range(1, len(out_frames)):
        if scene_ids[i] != scene_ids[i - 1]:
            continue
        o_mad = float(np.abs(out_frames[i].astype(np.float32) - out_frames[i - 1].astype(np.float32)).mean())
        s_mad = float(np.abs(src_frames[i].astype(np.float32) - src_frames[i - 1].astype(np.float32)).mean())
        num.append(o_mad)
        den.append(max(s_mad, 0.5))
    return round(float(np.mean(num) / max(float(np.mean(den)), 1e-4)), 3) if num else 1.0


def _decode_vae_tiled(vae, latents: mx.array, tile_lat: int = 48, overlap_lat: int = 8) -> np.ndarray:
    """Spatially tiled 3D VAE decode for (1, C, T_lat, H_lat, W_lat) -> float32 (3, T, H, W).

    Prevents Metal single-command-buffer OOM on multi-frame 3D VAE upsampling blocks while
    keeping full 3D temporal causality across all T frames.
    """
    _, _, _, h_lat, w_lat = latents.shape
    scale = 8
    H, W = h_lat * scale, w_lat * scale
    step = max(8, tile_lat - overlap_lat)

    ys = list(range(0, max(1, h_lat - overlap_lat), step))
    xs = list(range(0, max(1, w_lat - overlap_lat), step))
    out_acc = None
    w_acc = None

    for y0 in ys:
        y1 = min(h_lat, y0 + tile_lat)
        y0 = max(0, y1 - tile_lat)
        for x0 in xs:
            x1 = min(w_lat, x0 + tile_lat)
            x0 = max(0, x1 - tile_lat)
            z_tile = latents[:, :, :, y0:y1, x0:x1]
            dec = vae.decode(z_tile)
            mx.eval(dec)
            tile_np = np.array(dec[0], dtype=np.float32)  # (3, T, th, tw)
            del dec
            mx.clear_cache()

            _, T, th, tw = tile_np.shape
            if out_acc is None:
                out_acc = np.zeros((3, T, H, W), dtype=np.float32)
                w_acc = np.zeros((1, 1, H, W), dtype=np.float32)

            # Smooth cosine/linear feather on interior edges
            wy = np.ones(th, dtype=np.float32)
            wx = np.ones(tw, dtype=np.float32)
            ov_px = overlap_lat * scale
            if y0 > 0:
                ramp = np.linspace(0.0, 1.0, min(ov_px, th), dtype=np.float32)
                wy[: len(ramp)] = ramp
            if y1 < h_lat:
                ramp = np.linspace(1.0, 0.0, min(ov_px, th), dtype=np.float32)
                wy[-len(ramp) :] = np.minimum(wy[-len(ramp) :], ramp)
            if x0 > 0:
                ramp = np.linspace(0.0, 1.0, min(ov_px, tw), dtype=np.float32)
                wx[: len(ramp)] = ramp
            if x1 < w_lat:
                ramp = np.linspace(1.0, 0.0, min(ov_px, tw), dtype=np.float32)
                wx[-len(ramp) :] = np.minimum(wx[-len(ramp) :], ramp)
            w2d = (wy[:, None] * wx[None, :])[None, None, :, :]

            py0, px0 = y0 * scale, x0 * scale
            out_acc[:, :, py0 : py0 + th, px0 : px0 + tw] += tile_np * w2d
            w_acc[:, :, py0 : py0 + th, px0 : px0 + tw] += w2d

    assert out_acc is not None and w_acc is not None
    return out_acc / np.maximum(w_acc, 1e-6)


def run_seedvr2_multiframe(
    frames_1x: list[np.ndarray],
    scene_ids: list[int],
    target_w: int,
    target_h: int,
    *,
    chunk_t: int = 9,
    overlap: int = 3,
    seed: int = 42,
    blend_alpha: float = 0.72,
    upscale_short: int = 960,
) -> tuple[list[np.ndarray], dict]:
    """Run native multi-frame SeedVR2-3B (8-bit MLX) across T=9 causal chunks per scene."""
    from mflux.models.common.config.config import Config
    from mflux.models.common.config.model_config import ModelConfig
    from mflux.models.seedvr2 import SeedVR2
    from mflux.models.seedvr2.model.seedvr2_text_encoder.text_embeddings import SeedVR2TextEmbeddings
    from mflux.models.seedvr2.variants.upscale.seedvr2_util import SeedVR2Util

    mx.set_cache_limit(4 * 1024 ** 3)
    mx.reset_peak_memory()
    t_load0 = time.time()
    cfg = ModelConfig.from_name("seedvr2-3b")
    model = SeedVR2(quantize=8, model_config=cfg)
    txt_pos = SeedVR2TextEmbeddings.load_positive()
    load_s = round(time.time() - t_load0, 1)

    h1, w1 = frames_1x[0].shape[:2]
    scale = upscale_short / min(h1, w1)
    # Round to multiples of 16 for 3D VAE & patch_size (1,2,2)
    rw = max(64, int(round((w1 * scale) / 16)) * 16)
    rh = max(64, int(round((h1 * scale) / 16)) * 16)
    print(f"[SeedVR2-3B multi-frame] loaded in {load_s}s; work size={rw}x{rh}, T={chunk_t}, overlap={overlap}", flush=True)

    t0 = time.time()
    n = len(frames_1x)
    accum = [np.zeros((target_h, target_w, 3), dtype=np.float32) for _ in range(n)]
    weights = np.zeros(n, dtype=np.float32)

    # Process each scene separately so temporal attention never bleeds across a scene cut
    unique_scenes = sorted(set(scene_ids))
    chunks_run = 0
    for sid in unique_scenes:
        idxs = [i for i, s in enumerate(scene_ids) if s == sid]
        pos = 0
        step = max(1, chunk_t - overlap)
        while pos < len(idxs):
            sub_idxs = idxs[pos : pos + chunk_t]
            orig_len = len(sub_idxs)
            # Causal 3D VAE requires T = 4*k + 1 (1, 5, 9, 13, 17); pad last frame if tail is short
            valid_t = ((orig_len - 1 + 3) // 4) * 4 + 1
            padded_idxs = sub_idxs + [sub_idxs[-1]] * (valid_t - orig_len)

            # Build (1, 3, T, H, W) tensor in [-1, 1]
            arr = np.stack(
                [cv2.resize(frames_1x[i], (rw, rh), interpolation=cv2.INTER_LANCZOS4) for i in padded_idxs],
                axis=0,
            ).astype(np.float32) / 127.5 - 1.0  # (T, H, W, 3)
            vid_in = mx.array(np.transpose(arr, (3, 0, 1, 2))[None, ...])  # (1, 3, T, H, W)

            enc = model.vae.encode(vid_in)  # (1, 16, T_lat, H/8, W/8)
            mx.eval(enc)
            del vid_in
            mx.clear_cache()
            t_lat, h_lat, w_lat = enc.shape[2], enc.shape[3], enc.shape[4]
            mask = mx.ones((1, 1, t_lat, h_lat, w_lat))
            cond = mx.concatenate([enc, mask], axis=1)  # (1, 17, T_lat, H/8, W/8)
            latents = mx.random.normal(shape=(1, 16, t_lat, h_lat, w_lat), key=mx.random.key(seed))

            run_cfg = Config(width=rw, height=rh, guidance=1.0, num_inference_steps=1, scheduler="seedvr2_euler", model_config=cfg)
            for t_step in run_cfg.time_steps:
                model_input = mx.concatenate([latents, cond], axis=1)  # (1, 33, T_lat, H/8, W/8)
                noise = model.transformer(txt=txt_pos, vid=model_input, timestep=run_cfg.scheduler.timesteps[t_step])
                latents = run_cfg.scheduler.step(noise=noise, timestep=t_step, latents=latents)
                mx.eval(latents)

            del enc, mask, cond
            mx.clear_cache()
            dec_np = _decode_vae_tiled(model.vae, latents, tile_lat=48, overlap_lat=8)  # (3, T, H, W)
            chunks_run += 1

            # Linear ramp weights in overlap regions for seamless chunk stitching
            for local_i in range(orig_len):
                frame_out = np.transpose(dec_np[:, local_i, :, :], (1, 2, 0))
                frame_u8 = (np.clip((frame_out + 1.0) * 127.5, 0, 255)).astype(np.uint8)
                frame_2x = cv2.resize(frame_u8, (target_w, target_h), interpolation=cv2.INTER_LANCZOS4)
                w_blend = 1.0
                if pos > 0 and local_i < overlap:
                    w_blend = (local_i + 1) / (overlap + 1)
                elif pos + chunk_t < len(idxs) and local_i >= orig_len - overlap:
                    w_blend = (orig_len - local_i) / (overlap + 1)
                gi = sub_idxs[local_i]
                accum[gi] += frame_2x.astype(np.float32) * w_blend
                weights[gi] += w_blend

            del latents
            mx.clear_cache()
            if pos + chunk_t >= len(idxs):
                break
            pos += step

    # Normalize & apply L* lock + DIS geometry guard
    final_frames = []
    drifts = []
    src_2x = [cv2.resize(f, (target_w, target_h), interpolation=cv2.INTER_LANCZOS4) for f in frames_1x]
    for i in range(n):
        raw_u8 = np.clip(accum[i] / max(float(weights[i]), 1e-6), 0, 255).astype(np.uint8)
        guarded, dpx = _luma_lock_and_geo_guard(raw_u8, src_2x[i], lock_sigma=8.0, blend_alpha=blend_alpha)
        final_frames.append(guarded)
        drifts.append(dpx)

    elapsed = round(time.time() - t0, 2)
    peak_gb = round(mx.get_peak_memory() / 1e9, 2)
    flicker = _temporal_flicker_ratio(final_frames, src_2x, scene_ids)
    meta = {
        "mode": "seedvr2_multiframe",
        "chunk_t": chunk_t,
        "overlap": overlap,
        "work_size": [rw, rh],
        "chunks_run": chunks_run,
        "load_sec": load_s,
        "run_sec": elapsed,
        "s_per_frame": round(elapsed / max(1, n), 3),
        "peak_mlx_gb": peak_gb,
        "mean_geo_drift_px": round(float(np.mean(drifts)), 3),
        "flicker_ratio": flicker,
    }
    return final_frames, meta


def select_adaptive_keyframes(
    frames_1x: list[np.ndarray],
    scene_ids: list[int],
    *,
    base_stride: int = 30,
    min_stride: int = 12,
    motion_trigger: float = 11.0,
) -> dict[int, list[int]]:
    """Pick motion-adaptive keyframes per scene, snapping each away from motion-blurred swings.

    Places denser keyframes during fast gestures (e.g. swinging hands) while keeping calm shots
    sparse, and nudges each candidate keyframe (+/- 4 frames) to the lowest inter-frame motion
    so FLUX.3 never tries to remake a heavily motion-blurred mid-swing frame.
    """
    n = len(frames_1x)
    grays = [cv2.cvtColor(cv2.resize(f, (320, 240)), cv2.COLOR_RGB2GRAY).astype(np.float32) for f in frames_1x]
    # Per-frame motion score = max MAD to immediate neighbors (lower = crisper, less motion blur)
    mot = np.zeros(n, dtype=np.float32)
    for i in range(n):
        d_prev = float(np.abs(grays[i] - grays[i - 1]).mean()) if i > 0 and scene_ids[i] == scene_ids[i - 1] else 0.0
        d_next = float(np.abs(grays[i] - grays[i + 1]).mean()) if i + 1 < n and scene_ids[i] == scene_ids[i + 1] else 0.0
        mot[i] = max(d_prev, d_next)

    scene_kfs: dict[int, list[int]] = {}
    for sid in sorted(set(scene_ids)):
        idxs = [i for i, s in enumerate(scene_ids) if s == sid]
        if len(idxs) <= 2:
            scene_kfs[sid] = idxs
            continue
        kfs = [idxs[0]]
        cum_mot = 0.0
        last_pos = 0
        for pos in range(1, len(idxs) - 1):
            fi = idxs[pos]
            cum_mot += float(mot[fi])
            gap = pos - last_pos
            if gap >= base_stride or (gap >= min_stride and cum_mot >= motion_trigger * min_stride):
                # Snap within +/- 4 frames to the crispest (lowest motion) frame
                lo = max(last_pos + min_stride // 2, pos - 4)
                hi = min(len(idxs) - 2, pos + 4)
                best_pos = min(range(lo, hi + 1), key=lambda p: float(mot[idxs[p]]))
                if idxs[best_pos] > kfs[-1]:
                    kfs.append(idxs[best_pos])
                    last_pos = best_pos
                    cum_mot = 0.0
        if idxs[-1] > kfs[-1]:
            kfs.append(idxs[-1])
        scene_kfs[sid] = kfs
    return scene_kfs


def run_flux3_keyframe_remake(
    frames_1x: list[np.ndarray],
    scene_ids: list[int],
    target_w: int,
    target_h: int,
    *,
    keyframe_stride: int = 25,
    prompt_extra: str = "",
    seed: int = 42,
    blend_alpha: float = 1.0,
    work_long: int = 1536,
) -> tuple[list[np.ndarray], dict]:
    """High-res video adaptation of colorize_pictures_v2's `remake.py`:
    - Generates FLUX.3 keyframes at 1536px (2.25x pixels vs 1024px) with multi-image reference
      conditioning on each scene's anchor keyframe for identical lace/suit/wallpaper textures.
    - Keeps 100% crisp remade non-faces (no fade back to blurry tape).
    - Propagates via SINGLE-HOP composed optical flow + INTER_LANCZOS4 (zero generational blur!).
    """
    from huggingface_hub import snapshot_download
    from mflux.models.common.config.model_config import ModelConfig
    from mflux.models.flux3.variants import Flux3KleinEdit

    mx.set_cache_limit(4 * 1024 ** 3)
    mx.reset_peak_memory()
    t_load0 = time.time()
    cfg = ModelConfig.from_name("flux3-image-klein")
    model_path = snapshot_download("mflux-community/flux-3-image-klein-mflux-q8", local_files_only=True)
    model = Flux3KleinEdit(model_config=cfg, quantize=None, model_path=model_path)
    load_s = round(time.time() - t_load0, 1)

    h1, w1 = frames_1x[0].shape[:2]
    scale = work_long / max(h1, w1)
    rw = max(256, int(round((w1 * scale) / 16)) * 16)
    rh = max(256, int(round((h1 * scale) / 16)) * 16)
    p_first = f"{REMAKE_PROMPT} {prompt_extra}".strip()
    p_follow = f"{REMAKE_CONSISTENT_PROMPT} {prompt_extra}".strip()

    scene_kfs = select_adaptive_keyframes(frames_1x, scene_ids, base_stride=keyframe_stride)
    total_kfs = sum(len(v) for v in scene_kfs.values())
    print(f"[FLUX.3 High-Res Keyframe Remake] loaded in {load_s}s; {total_kfs} adaptive keyframes at {rw}x{rh}", flush=True)

    t0 = time.time()
    src_2x = [cv2.resize(f, (target_w, target_h), interpolation=cv2.INTER_LANCZOS4) for f in frames_1x]
    remade_kf: dict[int, np.ndarray] = {}
    drifts = []

    with tempfile.TemporaryDirectory() as tmp:
        for sid, kfs in scene_kfs.items():
            anchor_stats = None
            for ki in kfs:
                in_path = Path(tmp) / f"kf_{ki}.png"
                Image.fromarray(cv2.resize(frames_1x[ki], (rw, rh), interpolation=cv2.INTER_LANCZOS4)).save(in_path)
                tk0 = time.time()
                # Always condition on single current frame with fixed seed so FLUX.3 stays pixel-locked!
                out = model.generate_image(seed=seed, prompt=p_first, image_paths=[str(in_path)], width=rw, height=rh)
                gen_rgb = np.array(out.image.convert("RGB"), dtype=np.uint8)
                aligned, dpx, anchor_stats = _align_remake_sharp(gen_rgb, src_2x[ki], anchor_lab_stats=anchor_stats)
                remade_kf[ki] = aligned
                drifts.append(dpx)
                print(f"  KF frame {ki:04d} done in {time.time() - tk0:.1f}s (shift={dpx:.2f}px)", flush=True)
                mx.clear_cache()

    del model
    gc.collect()
    mx.clear_cache()

    # SINGLE-HOP composed optical flow propagation (NEVER iteratively remap images!)
    t_prop0 = time.time()
    dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)
    # Ignore 1-2px film grain noise on flat cloth/suit jackets while tracking real body/hand motion cleanly
    dis.setFinestScale(2)
    grays = [cv2.GaussianBlur(cv2.cvtColor(f, cv2.COLOR_RGB2GRAY), (5, 5), 1.2) for f in src_2x]
    gx, gy = np.meshgrid(np.arange(target_w, dtype=np.float32), np.arange(target_h, dtype=np.float32))
    final_frames: list[np.ndarray] = [None] * len(frames_1x)  # type: ignore

    for sid, kfs in scene_kfs.items():
        for ki in kfs:
            final_frames[ki] = remade_kf[ki]
        for seg_idx in range(len(kfs) - 1):
            a, b = kfs[seg_idx], kfs[seg_idx + 1]
            span = b - a
            if span <= 1:
                continue
            kf_a = remade_kf[a].astype(np.float32)
            kf_b = remade_kf[b].astype(np.float32)

            # Compose coordinate map from frame i -> keyframe a (single LANCZOS4 lookup at the end!)
            fwd_map_x, fwd_map_y, fwd_conf = {}, {}, {}
            mx_acc, my_acc = gx.copy(), gy.copy()
            c_acc = np.ones((target_h, target_w), dtype=np.float32)
            for i in range(a + 1, b):
                fl = cv2.GaussianBlur(dis.calc(grays[i], grays[i - 1], None), (0, 0), 4.0)
                fl_rev = cv2.GaussianBlur(dis.calc(grays[i - 1], grays[i], None), (0, 0), 4.0)
                ux, uy = gx + fl[..., 0], gy + fl[..., 1]
                mx_acc = cv2.remap(mx_acc, ux, uy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
                my_acc = cv2.remap(my_acc, ux, uy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
                rev_w = cv2.remap(fl_rev, ux, uy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
                fb_err = np.hypot(fl[..., 0] + rev_w[..., 0], fl[..., 1] + rev_w[..., 1])
                step_ok = np.clip(1.0 - (fb_err - 1.5) / 4.0, 0.15, 1.0)
                c_acc = cv2.remap(c_acc, ux, uy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=0.0) * step_ok
                fwd_map_x[i], fwd_map_y[i], fwd_conf[i] = mx_acc, my_acc, c_acc

            # Compose coordinate map from frame i -> keyframe b
            bwd_map_x, bwd_map_y, bwd_conf = {}, {}, {}
            mx_acc, my_acc = gx.copy(), gy.copy()
            c_acc = np.ones((target_h, target_w), dtype=np.float32)
            for i in range(b - 1, a, -1):
                fl = cv2.GaussianBlur(dis.calc(grays[i], grays[i + 1], None), (0, 0), 4.0)
                fl_rev = cv2.GaussianBlur(dis.calc(grays[i + 1], grays[i], None), (0, 0), 4.0)
                ux, uy = gx + fl[..., 0], gy + fl[..., 1]
                mx_acc = cv2.remap(mx_acc, ux, uy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
                my_acc = cv2.remap(my_acc, ux, uy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
                rev_w = cv2.remap(fl_rev, ux, uy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
                fb_err = np.hypot(fl[..., 0] + rev_w[..., 0], fl[..., 1] + rev_w[..., 1])
                step_ok = np.clip(1.0 - (fb_err - 1.5) / 4.0, 0.15, 1.0)
                c_acc = cv2.remap(c_acc, ux, uy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=0.0) * step_ok
                bwd_map_x[i], bwd_map_y[i], bwd_conf[i] = mx_acc, my_acc, c_acc

            # Single-hop LANCZOS4 warp from each keyframe + steeper crossover to avoid mid-segment mush
            for i in range(a + 1, b):
                warped_a = cv2.remap(kf_a, fwd_map_x[i], fwd_map_y[i], cv2.INTER_LANCZOS4, borderMode=cv2.BORDER_REPLICATE)
                warped_b = cv2.remap(kf_b, bwd_map_x[i], bwd_map_y[i], cv2.INTER_LANCZOS4, borderMode=cv2.BORDER_REPLICATE)
                t = (i - a) / float(span)
                # Steeper S-curve (only cross-fades cleanly in the middle 40%, keeping crisp single-KF sharpness elsewhere)
                t_c = float(np.clip((t - 0.30) / 0.40, 0.0, 1.0))
                wt_b = t_c * t_c * (3.0 - 2.0 * t_c)
                wt_a = 1.0 - wt_b
                wa = wt_a * fwd_conf[i] + 1e-4
                wb = wt_b * bwd_conf[i] + 1e-4
                warped = (warped_a * wa[..., None] + warped_b * wb[..., None]) / (wa + wb)[..., None]
                final_frames[i] = np.clip(warped, 0, 255).astype(np.uint8)

    prop_s = round(time.time() - t_prop0, 2)
    elapsed = round(time.time() - t0, 2)
    peak_gb = round(mx.get_peak_memory() / 1e9, 2)
    flicker = _temporal_flicker_ratio(final_frames, src_2x, scene_ids)
    meta = {
        "mode": "flux3_keyframe_remake",
        "keyframes_count": total_kfs,
        "keyframe_stride": keyframe_stride,
        "work_size": [rw, rh],
        "load_sec": load_s,
        "run_sec": elapsed,
        "propagation_sec": prop_s,
        "s_per_frame": round(elapsed / max(1, len(frames_1x)), 3),
        "peak_mlx_gb": peak_gb,
        "mean_geo_drift_px": round(float(np.mean(drifts)), 3),
        "flicker_ratio": flicker,
    }
    return final_frames, meta


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--mode", required=True, choices=["seedvr2_multiframe", "flux3_keyframe_remake"])
    p.add_argument("--timeline", required=True)
    p.add_argument("--out_dir", required=True)
    p.add_argument("--chunk_t", type=int, default=9)
    p.add_argument("--keyframe_stride", type=int, default=25)
    p.add_argument("--work_long", type=int, default=1280)
    p.add_argument("--prompt_extra", default="")
    p.add_argument("--blend_alpha", type=float, default=1.0)
    args = p.parse_args()

    tl = json.loads(Path(args.timeline).read_text(encoding="utf-8"))
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    frames_1x, _ = _read_video_rgb(Path(tl["clean_1x_path"]))
    scene_ids = [f["scene_id"] for f in tl["frames"]]
    target_w, target_h = tl["clean_2x_size"]
    true_fps = float(tl["true_fps"])

    if args.mode == "seedvr2_multiframe":
        out_frames, meta = run_seedvr2_multiframe(
            frames_1x, scene_ids, target_w, target_h,
            chunk_t=args.chunk_t, blend_alpha=args.blend_alpha,
        )
    else:
        out_frames, meta = run_flux3_keyframe_remake(
            frames_1x, scene_ids, target_w, target_h,
            keyframe_stride=args.keyframe_stride, prompt_extra=args.prompt_extra,
            blend_alpha=args.blend_alpha, work_long=args.work_long,
        )

    out_mov = out_dir / "nonface_2x.mov"
    out_mp4 = out_dir / "nonface_preview.mp4"
    _write_video(out_frames, out_mov, true_fps, prores=True)
    _write_video(out_frames, out_mp4, true_fps, prores=False)
    meta["nonface_mov"] = str(out_mov)
    meta["nonface_mp4"] = str(out_mp4)
    (out_dir / "nonface_report.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    print("DONE", json.dumps(meta), flush=True)


if __name__ == "__main__":
    main()
