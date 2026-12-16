"""Stage 1: Probe, SAR->1:1 normalization, active-frame crop, cadence decimate, and 1x/2x lock.

Guarantees exact 2.0x coordinate lock between clean_1x.mov and clean.mov, and records
exact timeline.json (clean_idx -> source_frame, pts_sec, scene_id) for downstream stages.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Optional

import cv2
import numpy as np


def _ffprobe_stream(video_path: Path) -> dict:
    cmd = [
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height,r_frame_rate,avg_frame_rate,sample_aspect_ratio,pix_fmt,color_space",
        "-show_entries", "format=duration",
        "-of", "json", str(video_path),
    ]
    data = json.loads(subprocess.check_output(cmd, text=True))
    s = data["streams"][0]
    num, den = (int(x) for x in s["r_frame_rate"].split("/"))
    sar_str = s.get("sample_aspect_ratio") or "1:1"
    if ":" in sar_str and sar_str != "0:1":
        sn, sd = (int(x) for x in sar_str.split(":"))
        sar = sn / sd if sd else 1.0
    else:
        sar = 1.0
    return {
        "width": int(s["width"]),
        "height": int(s["height"]),
        "fps_num": num,
        "fps_den": den,
        "fps": num / den,
        "sar": sar,
        "duration_sec": float(data["format"]["duration"]),
        "color_space": s.get("color_space") or "unknown",
    }


def _detect_active_crop(frames_bgr: list[np.ndarray], luma_thresh: int = 16, inset: int = 8) -> tuple[int, int, int, int]:
    """Find stable active picture box (x0, y0, w, h) excluding black pillarboxes/letterboxes."""
    h, w = frames_bgr[0].shape[:2]
    sample = frames_bgr[:: max(1, len(frames_bgr) // 30)]
    max_g = np.zeros((h, w), dtype=np.uint8)
    for f in sample:
        g = cv2.cvtColor(f, cv2.COLOR_BGR2GRAY)
        max_g = np.maximum(max_g, g)
    col_active = np.where(max_g.mean(axis=0) > luma_thresh)[0]
    row_active = np.where(max_g.mean(axis=1) > luma_thresh)[0]
    if col_active.size < 64 or row_active.size < 64:
        return 0, 0, w - (w % 2), h - (h % 2)
    x0 = min(w - 64, max(0, int(col_active[0]) + inset))
    x1 = max(x0 + 64, min(w, int(col_active[-1]) + 1 - inset))
    y0 = min(h - 64, max(0, int(row_active[0]) + inset))
    y1 = max(y0 + 64, min(h, int(row_active[-1]) + 1 - inset))
    cw = ((x1 - x0) // 16) * 16
    ch = ((y1 - y0) // 16) * 16
    return x0, y0, max(64, cw), max(64, ch)


def _detect_cadence_and_scenes(
    frames_bgr: list[np.ndarray],
    fps: float,
    *,
    dup_mad_thresh: float = 0.35,
    scene_mad_thresh: float = 24.0,
) -> tuple[list[int], float, list[int], dict]:
    """Identify exact duplicate frames (e.g., 25-in-30 telecine) and scene cuts.

    Returns (kept_indices, true_fps, scene_id_per_kept_frame, stats).
    """
    n = len(frames_bgr)
    if n <= 1:
        return list(range(n)), fps, [0] * n, {"cadence": "none", "dup_count": 0}

    grays = [cv2.cvtColor(cv2.resize(f, (320, 240)), cv2.COLOR_BGR2GRAY).astype(np.float32) for f in frames_bgr]
    mads = [float(np.abs(grays[i] - grays[i - 1]).mean()) for i in range(1, n)]
    dup_flags = [False] + [m < dup_mad_thresh for m in mads]
    dup_count = sum(dup_flags)
    dup_ratio = dup_count / max(1, n)

    # Check if exact duplicates follow a true 25-in-30 (~1/6 = 16.7%) or 24-in-30 (~20%) cadence
    if dup_ratio >= 0.08:
        kept = [i for i in range(n) if not dup_flags[i]]
        est_fps = fps * (len(kept) / n)
        # Snap to canonical broadcast/film rate when within 0.5 fps
        for canon in (25.0, 24.0, 23.976, 18.0, 16.0):
            if abs(est_fps - canon) < 0.6:
                est_fps = canon
                break
        cadence_label = f"decimated_{est_fps:g}fps"
    else:
        kept = list(range(n))
        est_fps = fps
        cadence_label = "none"

    # Scene cut detection on kept frames (combined luma MAD + HSV histogram correlation drop)
    scene_ids = [0]
    cur_scene = 0
    for k in range(1, len(kept)):
        i_prev, i_cur = kept[k - 1], kept[k]
        mad = float(np.abs(grays[i_cur] - grays[i_prev]).mean())
        h0 = cv2.calcHist([frames_bgr[i_prev]], [0, 1], None, [16, 16], [0, 256, 0, 256])
        h1 = cv2.calcHist([frames_bgr[i_cur]], [0, 1], None, [16, 16], [0, 256, 0, 256])
        cv2.normalize(h0, h0)
        cv2.normalize(h1, h1)
        corr = float(cv2.compareHist(h0, h1, cv2.HISTCMP_CORREL))
        if mad > scene_mad_thresh or (mad > 14.0 and corr < 0.62):
            cur_scene += 1
        scene_ids.append(cur_scene)

    # Flashbulb immunity: photographer camera flashes last 1-4 frames and return to the exact same scene.
    # If a short segment (<= 4 frames) is flanked by frames with high color correlation, merge it back!
    merged = True
    while merged:
        merged = False
        runs: list[tuple[int, int, int]] = []
        s0 = 0
        for k in range(1, len(scene_ids) + 1):
            if k == len(scene_ids) or scene_ids[k] != scene_ids[s0]:
                runs.append((scene_ids[s0], s0, k))
                s0 = k
        for r_idx in range(1, len(runs) - 1):
            _, a, b = runs[r_idx]
            if (b - a) <= 4:
                i_before = kept[a - 1]
                i_after = kept[b]
                hb = cv2.calcHist([frames_bgr[i_before]], [0, 1], None, [16, 16], [0, 256, 0, 256])
                ha = cv2.calcHist([frames_bgr[i_after]], [0, 1], None, [16, 16], [0, 256, 0, 256])
                cv2.normalize(hb, hb)
                cv2.normalize(ha, ha)
                if float(cv2.compareHist(hb, ha, cv2.HISTCMP_CORREL)) >= 0.70:
                    prev_sid = runs[r_idx - 1][0]
                    next_sid = runs[r_idx + 1][0]
                    for j in range(a, len(scene_ids)):
                        if scene_ids[j] in (runs[r_idx][0], next_sid):
                            scene_ids[j] = prev_sid
                    # Re-index scene_ids sequentially 0..M-1
                    remap_map: dict[int, int] = {}
                    new_sids = []
                    for s in scene_ids:
                        if s not in remap_map:
                            remap_map[s] = len(remap_map)
                        new_sids.append(remap_map[s])
                    scene_ids = new_sids
                    merged = True
                    break

    cur_scene = max(scene_ids) if scene_ids else 0
    stats = {
        "cadence": cadence_label,
        "source_frames": n,
        "kept_frames": len(kept),
        "dup_count": dup_count,
        "dup_ratio": round(dup_ratio, 4),
        "true_fps": est_fps,
        "num_scenes": cur_scene + 1,
    }
    return kept, est_fps, scene_ids, stats


def _mc_clean_scene(frames_bgr: list[np.ndarray], *, remove_dust: bool = True, chroma_clean: bool = True) -> list[np.ndarray]:
    """Symmetric motion-compensated 1-frame dust removal + 3-frame chroma denoise (DIS flow)."""
    n = len(frames_bgr)
    if n < 3 or (not remove_dust and not chroma_clean):
        return frames_bgr

    dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_FAST)
    grays = [cv2.cvtColor(f, cv2.COLOR_BGR2GRAY) for f in frames_bgr]
    h, w = grays[0].shape
    grid_x, grid_y = np.meshgrid(np.arange(w, dtype=np.float32), np.arange(h, dtype=np.float32))
    out = [frames_bgr[0].copy()]

    for i in range(1, n - 1):
        cur = frames_bgr[i].astype(np.float32)
        f_prev = dis.calc(grays[i], grays[i - 1], None)
        f_next = dis.calc(grays[i], grays[i + 1], None)
        # Forward-backward consistency mask (Carbon Plan §2.3: < 2.0 px)
        b_prev = dis.calc(grays[i - 1], grays[i], None)
        b_next = dis.calc(grays[i + 1], grays[i], None)

        mp_x, mp_y = grid_x + f_prev[..., 0], grid_y + f_prev[..., 1]
        mn_x, mn_y = grid_x + f_next[..., 0], grid_y + f_next[..., 1]
        prev_w = cv2.remap(frames_bgr[i - 1].astype(np.float32), mp_x, mp_y, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        next_w = cv2.remap(frames_bgr[i + 1].astype(np.float32), mn_x, mn_y, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)

        bp_w = cv2.remap(b_prev, mp_x, mp_y, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        bn_w = cv2.remap(b_next, mn_x, mn_y, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        err_p = np.hypot(f_prev[..., 0] + bp_w[..., 0], f_prev[..., 1] + bp_w[..., 1])
        err_n = np.hypot(f_next[..., 0] + bn_w[..., 0], f_next[..., 1] + bn_w[..., 1])
        good = (err_p < 2.0) & (err_n < 2.0)

        res = cur.copy()
        if remove_dust:
            # Isolated 1-frame dark or bright dust/specks: differs strongly from BOTH neighbors while neighbors agree
            lc = cv2.cvtColor(cur / 255.0, cv2.COLOR_BGR2GRAY) * 255.0
            lp = cv2.cvtColor(prev_w / 255.0, cv2.COLOR_BGR2GRAY) * 255.0
            ln = cv2.cvtColor(next_w / 255.0, cv2.COLOR_BGR2GRAY) * 255.0
            nb_agree = np.abs(lp - ln) < 14.0
            nb_mid = 0.5 * (lp + ln)
            outlier = good & nb_agree & (np.abs(lc - nb_mid) > 22.0)
            if outlier.any():
                avg_rgb = 0.5 * (prev_w + next_w)
                res[outlier] = avg_rgb[outlier]

        if chroma_clean:
            # Motion-compensated 3-frame chroma (a*/b*) averaging kills VHS/film color crawl without luma ghosting
            lab_c = cv2.cvtColor(np.clip(res / 255.0, 0, 1), cv2.COLOR_BGR2LAB)
            lab_p = cv2.cvtColor(np.clip(prev_w / 255.0, 0, 1), cv2.COLOR_BGR2LAB)
            lab_n = cv2.cvtColor(np.clip(next_w / 255.0, 0, 1), cv2.COLOR_BGR2LAB)
            ab_avg = 0.5 * lab_c[..., 1:] + 0.25 * lab_p[..., 1:] + 0.25 * lab_n[..., 1:]
            lab_c[..., 1:][good] = ab_avg[good]
            res = np.clip(cv2.cvtColor(lab_c, cv2.COLOR_LAB2BGR), 0, 1) * 255.0

        out.append(np.clip(res, 0, 255).astype(np.uint8))

    out.append(frames_bgr[-1].copy())
    return out


def _write_video_ffmpeg(frames_bgr: list[np.ndarray], out_path: Path, fps: float, *, prores: bool = True, cas: float = 0.0) -> None:
    h, w = frames_bgr[0].shape[:2]
    vf = [f"cas={cas:g}"] if cas > 0 else []
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{w}x{h}", "-r", f"{fps:.6f}",
        "-i", "-",
    ]
    if vf:
        cmd += ["-vf", ",".join(vf)]
    if prores:
        cmd += ["-c:v", "prores_videotoolbox", "-profile:v", "3", "-pix_fmt", "yuv422p10le", str(out_path)]
    else:
        cmd += ["-c:v", "h264_videotoolbox", "-b:v", "14M", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out_path)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    assert proc.stdin is not None
    for f in frames_bgr:
        proc.stdin.write(f.tobytes())
    proc.stdin.close()
    rc = proc.wait()
    if rc != 0:
        raise RuntimeError(f"ffmpeg encode failed ({rc}) for {out_path}")


def run_stage1_clean(
    video_path: Path,
    out_dir: Path,
    start_sec: float,
    duration_sec: float,
    *,
    preset: str = "tape",
    crop_pillarbox: bool = True,
    write_2x: bool = True,
) -> dict:
    """Extract, SAR-normalize, crop active frame, decimate cadence, MC clean, and write 1x (and optional 2x) streams."""
    video_path = Path(video_path).expanduser().resolve()
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    probe = _ffprobe_stream(video_path)
    disp_w = int(round(probe["width"] * probe["sar"] / 2.0)) * 2
    disp_h = probe["height"]

    # Decode window to square-pixel raw BGR24 frames via ffmpeg (streaming to avoid holding raw bytes + list twice)
    vf = f"scale={disp_w}:{disp_h}:flags=lanczos,setsar=1"
    cmd = [
        "ffmpeg", "-v", "error",
        "-ss", f"{start_sec:.6f}", "-t", f"{duration_sec:.6f}",
        "-i", str(video_path),
        "-vf", vf,
        "-f", "rawvideo", "-pix_fmt", "bgr24", "-",
    ]
    frame_bytes = disp_w * disp_h * 3
    frames: list[np.ndarray] = []
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdout is not None
    try:
        while True:
            buf = proc.stdout.read(frame_bytes)
            if len(buf) < frame_bytes:
                break
            frames.append(np.frombuffer(buf, dtype=np.uint8).reshape(disp_h, disp_w, 3).copy())
    finally:
        proc.stdout.close()
        err = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
        rc = proc.wait()
    if rc != 0 and not frames:
        raise RuntimeError(f"ffmpeg decode failed ({rc}) for {video_path}: {err[-300:]}")
    if not frames:
        raise RuntimeError(f"No frames decoded from {video_path} at {start_sec}s..{start_sec + duration_sec}s")

    # Crop black pillarboxes so models focus 100% on active pixels
    if crop_pillarbox:
        cx, cy, cw, ch = _detect_active_crop(frames)
    else:
        cx, cy, cw, ch = 0, 0, (disp_w // 16) * 16, (disp_h // 16) * 16
    frames_1x = [f[cy : cy + ch, cx : cx + cw].copy() for f in frames]
    del frames

    # Detect exact-duplicate cadence & scene cuts
    kept_idxs, true_fps, scene_ids, cadence_stats = _detect_cadence_and_scenes(frames_1x, probe["fps"])
    kept_1x = [frames_1x[i] for i in kept_idxs]
    del frames_1x

    # Per-scene motion-compensated dust & chroma cleaning
    cleaned_1x: list[np.ndarray] = []
    num_scenes = cadence_stats["num_scenes"]
    for sid in range(num_scenes):
        s_indices = [k for k, sc in enumerate(scene_ids) if sc == sid]
        s_frames = [kept_1x[k] for k in s_indices]
        cleaned_scene = _mc_clean_scene(
            s_frames,
            remove_dust=True,
            chroma_clean=True,
        )
        cleaned_1x.extend(cleaned_scene)
    del kept_1x

    # Exact 2.0x locked target dimensions
    w2, h2 = cw * 2, ch * 2
    clean_1x_path = out_dir / "clean_1x.mov"
    clean_2x_path = out_dir / "clean.mov"
    preview_path = out_dir / "clean_preview.mp4"

    _write_video_ffmpeg(cleaned_1x, clean_1x_path, true_fps, prores=True, cas=0.0)
    if write_2x:
        cleaned_2x = [cv2.resize(f, (w2, h2), interpolation=cv2.INTER_LANCZOS4) for f in cleaned_1x]
        _write_video_ffmpeg(cleaned_2x, clean_2x_path, true_fps, prores=True, cas=0.35)
        _write_video_ffmpeg(cleaned_2x, preview_path, true_fps, prores=False, cas=0.35)
        del cleaned_2x

    timeline = {
        "source_path": str(video_path),
        "preset": preset,
        "start_sec": start_sec,
        "duration_sec": duration_sec,
        "source_probe": probe,
        "display_size": [disp_w, disp_h],
        "active_crop": [cx, cy, cw, ch],
        "clean_1x_size": [cw, ch],
        "clean_2x_size": [w2, h2],
        "true_fps": true_fps,
        "cadence": cadence_stats,
        "clean_1x_path": str(clean_1x_path),
        "clean_2x_path": str(clean_2x_path),
        "clean_preview_path": str(preview_path),
        "frames": [
            {
                "clean_idx": ci,
                "src_frame_offset": int(kept_idxs[ci]),
                "pts_sec": round(start_sec + kept_idxs[ci] / probe["fps"], 4),
                "scene_id": int(scene_ids[ci]),
            }
            for ci in range(len(cleaned_1x))
        ],
    }
    (out_dir / "timeline.json").write_text(json.dumps(timeline, indent=2) + "\n", encoding="utf-8")
    return timeline
