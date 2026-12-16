"""Quantitative frame-to-frame temporal smoothness, jerk, and flicker grading.

Evaluates a restored video against its clean source using bidirectional optical flow
(RAFT-small on MPS, or DIS fallback on CPU) on a 64x64 spatial tile grid so localized
artifacts (a flickering finger, a jumping hand, a disappearing microphone) can NEVER
hide inside a whole-frame average.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path

import cv2
import numpy as np


@dataclass
class FrameSpike:
    frame: int
    time_s: float
    worst_tile_jerk: float
    src_tile_jerk: float
    jerk_ratio: float
    worst_tile_mc_err: float
    src_tile_mc_err: float
    tile_box: list[int]  # [x0, y0, x1, y1]
    region_hint: str


@dataclass
class TemporalGradeReport:
    overall_score: float       # 0..100
    letter_grade: str          # A+, A, B+, B, C, D, F
    passed: bool               # overall >= 85 and no severe localized jerk spikes
    frames_evaluated: int
    fps: float
    # Component scores (0..100)
    global_smoothness_score: float
    local_stability_score: float
    abrupt_jump_score: float
    sharpness_score: float
    # Raw physical metrics (out vs src)
    mean_mc_err_out: float
    mean_mc_err_src: float
    mean_jerk_out: float
    mean_jerk_src: float
    p95_worst_tile_jerk_out: float
    p95_worst_tile_jerk_src: float
    max_worst_tile_jerk_out: float
    max_worst_tile_jerk_src: float
    abrupt_frame_frac: float       # fraction of frames with worst-tile jump far above src
    abrupt_frame_count: int
    sharpness_ratio_vs_src: float  # Laplacian energy ratio (>= 1.0 means sharper than src)
    # Named ROI breakdowns (optional)
    roi_metrics: dict[str, dict[str, float]]
    # Top offending frames with exact (x, y) coordinates
    top_spikes: list[dict]


def _score_to_letter(score: float) -> str:
    if score >= 95:
        return "A+"
    if score >= 90:
        return "A"
    if score >= 85:
        return "B+"
    if score >= 78:
        return "B"
    if score >= 68:
        return "C"
    if score >= 55:
        return "D"
    return "F"


def _tile_max_and_box(err_map: np.ndarray, valid_mask: np.ndarray, tile: int = 64, stride: int = 32) -> tuple[float, list[int]]:
    """Return worst mean error over overlapping tile x tile patches with >= 40% valid pixels."""
    h, w = err_map.shape
    best_val = 0.0
    best_box = [0, 0, min(tile, w), min(tile, h)]
    # Use integral images for fast exact sliding-window tile averages
    e_masked = (err_map * valid_mask).astype(np.float64)
    v_f = valid_mask.astype(np.float64)
    ie = cv2.integral(e_masked)
    iv = cv2.integral(v_f)
    min_valid = 0.40 * tile * tile
    for y0 in range(0, max(1, h - tile + 1), stride):
        y1 = min(h, y0 + tile)
        for x0 in range(0, max(1, w - tile + 1), stride):
            x1 = min(w, x0 + tile)
            v_sum = iv[y1, x1] - iv[y0, x1] - iv[y1, x0] + iv[y0, x0]
            if v_sum < min_valid:
                continue
            e_sum = ie[y1, x1] - ie[y0, x1] - ie[y1, x0] + ie[y0, x0]
            val = float(e_sum / v_sum)
            if val > best_val:
                best_val = val
                best_box = [x0, y0, x1, y1]
    return best_val, best_box


def _laplacian_sharpness(frames_rgb: list[np.ndarray], step: int = 5) -> float:
    vals = []
    for f in frames_rgb[::step]:
        g = cv2.cvtColor(f, cv2.COLOR_RGB2GRAY).astype(np.float32)
        lap = cv2.Laplacian(g, cv2.CV_32F, ksize=3)
        vals.append(float(np.std(lap)))
    return float(np.mean(vals)) if vals else 0.0


def _hint_region(box: list[int], rois: dict[str, tuple[int, int, int, int]]) -> str:
    if not rois:
        return "frame"
    cx = 0.5 * (box[0] + box[2])
    cy = 0.5 * (box[1] + box[3])
    for name, (x0, y0, x1, y1) in rois.items():
        if x0 <= cx <= x1 and y0 <= cy <= y1:
            return name
    return "background/other"


def evaluate_temporal_smoothness(
    src_frames: list[np.ndarray],
    out_frames: list[np.ndarray],
    fl_prev: dict[int, np.ndarray],
    fl_next: dict[int, np.ndarray],
    scene_ids: list[int],
    *,
    fps: float = 25.0,
    rois: dict[str, tuple[int, int, int, int]] | None = None,
    tile: int = 64,
) -> TemporalGradeReport:
    """Grade frame-to-frame temporal smoothness & localized flicker on a 0..100 scale.

    Uses `src` optical flow to warp frames `t-1` and `t+1` into `t`, then evaluates:
    1. First-order motion-compensated error: `|I[t] - warp(I[t-1])|`
    2. Second-order temporal jerk (catches A->B->A flickering & layer pops):
       `|I[t] - 0.5 * (warp(I[t-1]) + warp(I[t+1]))|`
    3. Localized 64x64 worst-tile jerk and jump excess above the source video.
    4. Sharpness preservation vs source (Laplacian std).
    """
    n = min(len(src_frames), len(out_frames))
    h, w = out_frames[0].shape[:2]
    gx, gy = np.meshgrid(np.arange(w, dtype=np.float32), np.arange(h, dtype=np.float32))
    rois = rois or {}

    src_u8 = [
        cv2.resize(f, (w, h), interpolation=cv2.INTER_AREA) if f.shape[:2] != (h, w) else f
        for f in src_frames[:n]
    ]
    out_u8 = out_frames[:n]

    def _full_flow(fl: np.ndarray) -> np.ndarray:
        fh, fw = fl.shape[:2]
        if (fw, fh) == (w, h):
            return fl.astype(np.float32, copy=False)
        ff = cv2.resize(fl.astype(np.float32), (w, h), interpolation=cv2.INTER_LINEAR)
        ff[..., 0] *= w / float(fw)
        ff[..., 1] *= h / float(fh)
        return ff

    mean_mc_out, mean_mc_src = [], []
    mean_jk_out, mean_jk_src = [], []
    worst_jk_out, worst_jk_src = [], []
    spikes: list[FrameSpike] = []
    abrupt_count = 0

    roi_acc: dict[str, dict[str, list[float]]] = {
        name: {"mc_out": [], "mc_src": [], "jk_out": [], "jk_src": [], "p95_jk_out": [], "p95_jk_src": []}
        for name in rois
    }

    for i in range(1, n - 1):
        if scene_ids[i] != scene_ids[i - 1] or scene_ids[i] != scene_ids[i + 1]:
            continue
        if i not in fl_prev or i not in fl_next or (i - 1) not in fl_next or (i + 1) not in fl_prev:
            continue

        fp = _full_flow(fl_prev[i])
        fn = _full_flow(fl_next[i])
        bp = _full_flow(fl_next[i - 1])
        bn = _full_flow(fl_prev[i + 1])
        px, py = gx + fp[..., 0], gy + fp[..., 1]
        nx, ny = gx + fn[..., 0], gy + fn[..., 1]

        bp_w = cv2.remap(bp, px, py, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        bn_w = cv2.remap(bn, nx, ny, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        err_p = np.hypot(fp[..., 0] + bp_w[..., 0], fp[..., 1] + bp_w[..., 1])
        err_n = np.hypot(fn[..., 0] + bn_w[..., 0], fn[..., 1] + bn_w[..., 1])

        in_p = (px >= 2) & (px <= w - 3) & (py >= 2) & (py <= h - 3)
        in_n = (nx >= 2) & (nx <= w - 3) & (ny >= 2) & (ny <= h - 3)
        valid_p = (err_p < 2.2) & in_p
        valid_both = valid_p & (err_n < 2.2) & in_n
        if valid_both.mean() < 0.05:
            continue

        # Stream-convert only [i-1, i, i+1] to float32 (zero multi-GB RAM spike!)
        o_m1, o_0, o_p1 = out_u8[i - 1].astype(np.float32), out_u8[i].astype(np.float32), out_u8[i + 1].astype(np.float32)
        s_m1, s_0, s_p1 = src_u8[i - 1].astype(np.float32), src_u8[i].astype(np.float32), src_u8[i + 1].astype(np.float32)

        o_prev = cv2.remap(o_m1, px, py, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        o_next = cv2.remap(o_p1, nx, ny, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        s_prev = cv2.remap(s_m1, px, py, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        s_next = cv2.remap(s_p1, nx, ny, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)

        mc_o = np.abs(o_0 - o_prev).mean(axis=2)
        mc_s = np.abs(s_0 - s_prev).mean(axis=2)
        jk_o = np.abs(o_0 - 0.5 * (o_prev + o_next)).mean(axis=2)
        jk_s = np.abs(s_0 - 0.5 * (s_prev + s_next)).mean(axis=2)

        # Also measure UNMASKED 2nd-order raw temporal jerk (catches fast-moving hands/disocclusions
        # even where optical flow FB-check fails!)
        raw_jk_o = np.abs(o_0 - 0.5 * (o_m1 + o_p1)).mean(axis=2)
        raw_jk_s = np.abs(s_0 - 0.5 * (s_m1 + s_p1)).mean(axis=2)
        # On valid-flow pixels use motion-compensated jerk; on disoccluded/fast-moving pixels use
        # excess raw jerk above source so fast-swinging hands can NEVER evade grading!
        comb_jk_o = np.where(valid_both, jk_o, np.maximum(0.0, raw_jk_o - 1.20 * raw_jk_s) + 0.5 * raw_jk_s)
        comb_jk_s = np.where(valid_both, jk_s, 0.5 * raw_jk_s)
        all_ones = np.ones((h, w), dtype=np.float32)

        mean_mc_out.append(float(mc_o[valid_p].mean()))
        mean_mc_src.append(float(mc_s[valid_p].mean()))
        mean_jk_out.append(float(comb_jk_o.mean()))
        mean_jk_src.append(float(comb_jk_s.mean()))

        w_jk_o, box_o = _tile_max_and_box(comb_jk_o, all_ones, tile=tile, stride=tile // 2)
        # Measure source jerk in that same tile AND source worst tile
        x0, y0, x1, y1 = box_o
        s_jk_same = float(comb_jk_s[y0:y1, x0:x1].mean())
        w_jk_s, _ = _tile_max_and_box(comb_jk_s, all_ones, tile=tile, stride=tile // 2)
        mc_o_same = float(mc_o[y0:y1, x0:x1].mean())
        mc_s_same = float(mc_s[y0:y1, x0:x1].mean())

        worst_jk_out.append(w_jk_o)
        worst_jk_src.append(w_jk_s)

        # An abrupt localized jump is a tile whose jerk is significantly higher than natural source motion/noise
        if w_jk_o > max(7.0, 1.40 * w_jk_s + 2.0):
            abrupt_count += 1

        spikes.append(
            FrameSpike(
                frame=i,
                time_s=round(i / max(fps, 1.0), 2),
                worst_tile_jerk=round(w_jk_o, 2),
                src_tile_jerk=round(s_jk_same, 2),
                jerk_ratio=round(w_jk_o / max(s_jk_same, 1.0), 2),
                worst_tile_mc_err=round(mc_o_same, 2),
                src_tile_mc_err=round(mc_s_same, 2),
                tile_box=box_o,
                region_hint=_hint_region(box_o, rois),
            )
        )

        # Per-ROI tracking using combined jerk on ALL pixels in the ROI (never hides fast hands!)
        for name, (rx0, ry0, rx1, ry1) in rois.items():
            rx0c, ry0c = max(0, rx0), max(0, ry0)
            rx1c, ry1c = min(w, rx1), min(h, ry1)
            if rx1c <= rx0c or ry1c <= ry0c:
                continue
            roi_acc[name]["mc_out"].append(float(mc_o[ry0c:ry1c, rx0c:rx1c].mean()))
            roi_acc[name]["mc_src"].append(float(mc_s[ry0c:ry1c, rx0c:rx1c].mean()))
            jo_sub = comb_jk_o[ry0c:ry1c, rx0c:rx1c]
            js_sub = comb_jk_s[ry0c:ry1c, rx0c:rx1c]
            roi_acc[name]["jk_out"].append(float(jo_sub.mean()))
            roi_acc[name]["jk_src"].append(float(js_sub.mean()))
            roi_acc[name]["p95_jk_out"].append(float(np.percentile(jo_sub, 95)))
            roi_acc[name]["p95_jk_src"].append(float(np.percentile(js_sub, 95)))

    m_mc_o = float(np.mean(mean_mc_out)) if mean_mc_out else 0.0
    m_mc_s = float(np.mean(mean_mc_src)) if mean_mc_src else 1.0
    m_jk_o = float(np.mean(mean_jk_out)) if mean_jk_out else 0.0
    m_jk_s = float(np.mean(mean_jk_src)) if mean_jk_src else 1.0
    p95_wjk_o = float(np.percentile(worst_jk_out, 95)) if worst_jk_out else 0.0
    p95_wjk_s = float(np.percentile(worst_jk_src, 95)) if worst_jk_src else 1.0
    max_wjk_o = float(np.max(worst_jk_out)) if worst_jk_out else 0.0
    max_wjk_s = float(np.max(worst_jk_src)) if worst_jk_src else 1.0
    eval_n = max(1, len(mean_jk_out))
    abrupt_frac = abrupt_count / float(eval_n)

    sharp_out = _laplacian_sharpness(out_frames[:n])
    sharp_src = _laplacian_sharpness(
        [cv2.resize(f, (w, h), interpolation=cv2.INTER_AREA) if f.shape[:2] != (h, w) else f for f in src_frames[:n]]
    )
    sharp_ratio = sharp_out / max(sharp_src, 1e-4)

    # Component scores (0..100), calibrated so:
    # - Global smoothness: <= 1.0x source jerk -> 100, 2.0x -> 50
    jk_ratio_global = m_jk_o / max(m_jk_s, 0.5)
    global_score = float(np.clip(100.0 - max(0.0, jk_ratio_global - 0.85) * 45.0, 0.0, 100.0))

    # - Local stability: penalizes worst-tile 95th percentile & peak jerk (targets < 6.0 gray levels / <= 1.2x src)
    local_excess = max(0.0, p95_wjk_o - max(4.5, p95_wjk_s))
    peak_excess = max(0.0, max_wjk_o - max(7.5, max_wjk_s * 1.3))
    local_score = float(np.clip(100.0 - local_excess * 5.5 - peak_excess * 2.0, 0.0, 100.0))

    # - Abrupt-jump freedom: 0% abrupt frames -> 100, 10% -> 70, 30% -> 10
    abrupt_score = float(np.clip(100.0 - abrupt_frac * 300.0, 0.0, 100.0))

    # - Sharpness preservation (prevents gaming by over-blurring): >= 1.25x src -> 100
    sharp_score = float(np.clip(min(1.0, sharp_ratio / 1.25) * 100.0, 0.0, 100.0))

    # Weighted overall score (heavily weights localized stability & abrupt-jump freedom!)
    overall = round(
        0.20 * global_score + 0.40 * local_score + 0.30 * abrupt_score + 0.10 * sharp_score,
        1,
    )
    passed = overall >= 85.0 and abrupt_frac <= 0.05 and p95_wjk_o <= max(8.0, p95_wjk_s * 1.45)

    roi_summary: dict[str, dict[str, float]] = {}
    for name, acc in roi_acc.items():
        if not acc["jk_out"]:
            continue
        roi_summary[name] = {
            "mean_mc_out": round(float(np.mean(acc["mc_out"])), 2),
            "mean_mc_src": round(float(np.mean(acc["mc_src"])), 2),
            "mean_jerk_out": round(float(np.mean(acc["jk_out"])), 2),
            "mean_jerk_src": round(float(np.mean(acc["jk_src"])), 2),
            "p95_jerk_out": round(float(np.mean(acc["p95_jk_out"])), 2),
            "p95_jerk_src": round(float(np.mean(acc["p95_jk_src"])), 2),
            "max_p95_jerk_out": round(float(np.max(acc["p95_jk_out"])), 2),
            "jerk_ratio": round(float(np.mean(acc["jk_out"])) / max(float(np.mean(acc["jk_src"])), 0.1), 2),
        }

    top_spikes = [asdict(s) for s in sorted(spikes, key=lambda s: s.worst_tile_jerk, reverse=True)[:12]]

    return TemporalGradeReport(
        overall_score=overall,
        letter_grade=_score_to_letter(overall),
        passed=passed,
        frames_evaluated=eval_n,
        fps=round(fps, 3),
        global_smoothness_score=round(global_score, 1),
        local_stability_score=round(local_score, 1),
        abrupt_jump_score=round(abrupt_score, 1),
        sharpness_score=round(sharp_score, 1),
        mean_mc_err_out=round(m_mc_o, 2),
        mean_mc_err_src=round(m_mc_s, 2),
        mean_jerk_out=round(m_jk_o, 2),
        mean_jerk_src=round(m_jk_s, 2),
        p95_worst_tile_jerk_out=round(p95_wjk_o, 2),
        p95_worst_tile_jerk_src=round(p95_wjk_s, 2),
        max_worst_tile_jerk_out=round(max_wjk_o, 2),
        max_worst_tile_jerk_src=round(max_wjk_s, 2),
        abrupt_frame_frac=round(abrupt_frac, 4),
        abrupt_frame_count=abrupt_count,
        sharpness_ratio_vs_src=round(sharp_ratio, 2),
        roi_metrics=roi_summary,
        top_spikes=top_spikes,
    )


def save_grade_report(report: TemporalGradeReport, path: Path) -> None:
    path.write_text(json.dumps(asdict(report), indent=2) + "\n", encoding="utf-8")


@dataclass
class GhostFlaw:
    frame: int
    time_s: float
    worst_tile_ghost: float    # 0..100 (0 = perfectly aligned, >15 = visible double exposure)
    mean_shift_px: float       # mean optical-flow misalignment inside the offending tile
    p95_shift_px: float
    tile_box: list[int]        # [x0, y0, x1, y1]
    region_hint: str


@dataclass
class DoubleExposureReport:
    ghost_score: float         # 0..100 (100 = zero double exposures)
    letter_grade: str
    passed: bool               # ghost_score >= 88 and severe_ghost_frames == 0
    blended_frames_checked: int
    ghost_frame_count: int     # frames with worst_tile_ghost >= 15.0
    severe_ghost_frames: int   # frames with worst_tile_ghost >= 28.0
    max_tile_ghost: float
    p95_tile_ghost: float
    max_tile_shift_px: float
    top_flaws: list[dict]


def measure_blend_ghost_frame(
    img_a_f32: np.ndarray,
    img_b_f32: np.ndarray,
    weight_a: np.ndarray,
    weight_b: np.ndarray,
    frame_idx: int,
    *,
    fps: float = 25.0,
    rois: dict[str, tuple[int, int, int, int]] | None = None,
    tile: int = 64,
) -> GhostFlaw | None:
    """Detect double-exposure / ghosting (e.g. double fingers or double mic) between two blended layers.

    Evaluates dense DIS optical flow misalignment AND Sobel edge disagreement weighted by
    `4 * w_a * w_b` (peaks at 1.0 during a 50/50 crossfade, 0.0 when a single layer owns the pixel).
    Returns None if fewer than 0.1% of pixels have meaningful overlap.
    """
    h, w = img_a_f32.shape[:2]
    w_sum = np.maximum(weight_a + weight_b, 1e-6)
    p_a = weight_a / w_sum
    p_b = weight_b / w_sum
    # Effective overlap weight: only counts where BOTH layers contribute AND combined weight is real
    mix = (4.0 * p_a * p_b * np.clip(w_sum, 0.0, 1.0)).astype(np.float32)
    if float((mix > 0.15).mean()) < 0.001:
        return None

    # Compute fast dense DIS misalignment at half-res (exact enough to catch 1.5+ px double edges)
    hw, hh = w // 2, h // 2
    g_a = cv2.cvtColor(np.clip(cv2.resize(img_a_f32, (hw, hh), interpolation=cv2.INTER_AREA), 0, 255).astype(np.uint8), cv2.COLOR_RGB2GRAY)
    g_b = cv2.cvtColor(np.clip(cv2.resize(img_b_f32, (hw, hh), interpolation=cv2.INTER_AREA), 0, 255).astype(np.uint8), cv2.COLOR_RGB2GRAY)
    mix_h = cv2.resize(mix, (hw, hh), interpolation=cv2.INTER_AREA)

    dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)
    fl = dis.calc(g_a, g_b, None)
    # Scale flow magnitude back to full-res pixels
    shift_px = np.hypot(fl[..., 0] * (w / float(hw)), fl[..., 1] * (h / float(hh))).astype(np.float32)

    # Edge disagreement: double exposures occur where sharp edges exist in A or B at mismatched positions
    ea = np.hypot(
        cv2.Sobel(g_a.astype(np.float32), cv2.CV_32F, 1, 0, ksize=3),
        cv2.Sobel(g_a.astype(np.float32), cv2.CV_32F, 0, 1, ksize=3),
    )
    eb = np.hypot(
        cv2.Sobel(g_b.astype(np.float32), cv2.CV_32F, 1, 0, ksize=3),
        cv2.Sobel(g_b.astype(np.float32), cv2.CV_32F, 0, 1, ksize=3),
    )
    edge_disag = np.abs(ea - eb)
    # Ghost energy 0..100: requires (1) 50/50 overlap, (2) >1.5px misalignment, (3) visible edge conflict
    ghost_map = (
        mix_h
        * np.clip((shift_px - 1.5) / 5.5, 0.0, 1.0)
        * np.clip((edge_disag - 18.0) / 55.0, 0.0, 1.0)
        * 100.0
    ).astype(np.float32)

    tile_h = max(16, tile // 2)
    stride_h = max(8, tile_h // 2)
    valid_h = (mix_h > 0.15).astype(np.float32)
    worst_g, box_h = _tile_max_and_box(ghost_map, valid_h, tile=tile_h, stride=stride_h)
    if worst_g <= 0.0:
        return None
    x0h, y0h, x1h, y1h = box_h
    sub_sh = shift_px[y0h:y1h, x0h:x1h]
    sub_m = mix_h[y0h:y1h, x0h:x1h] > 0.15
    sh_vals = sub_sh[sub_m] if sub_m.any() else sub_sh.reshape(-1)
    box_full = [int(x0h * w / hw), int(y0h * h / hh), int(x1h * w / hw), int(y1h * h / hh)]

    return GhostFlaw(
        frame=frame_idx,
        time_s=round(frame_idx / max(fps, 1.0), 2),
        worst_tile_ghost=round(worst_g, 2),
        mean_shift_px=round(float(np.mean(sh_vals)), 2),
        p95_shift_px=round(float(np.percentile(sh_vals, 95)), 2),
        tile_box=box_full,
        region_hint=_hint_region(box_full, rois or {}),
    )


def summarize_double_exposure(flaws: list[GhostFlaw], total_frames: int) -> DoubleExposureReport:
    """Summarize per-frame double-exposure measurements into a 0..100 grade."""
    if not flaws:
        return DoubleExposureReport(
            ghost_score=100.0,
            letter_grade="A+",
            passed=True,
            blended_frames_checked=0,
            ghost_frame_count=0,
            severe_ghost_frames=0,
            max_tile_ghost=0.0,
            p95_tile_ghost=0.0,
            max_tile_shift_px=0.0,
            top_flaws=[],
        )
    vals = [f.worst_tile_ghost for f in flaws]
    ghost_cnt = sum(1 for v in vals if v >= 15.0)
    severe_cnt = sum(1 for v in vals if v >= 28.0)
    max_g = float(max(vals))
    p95_g = float(np.percentile(vals, 95))
    max_sh = float(max(f.mean_shift_px for f in flaws))
    frac = ghost_cnt / float(max(1, total_frames))

    # Score penalizes BOTH peak ghost severity AND fraction of frames affected
    score = float(np.clip(100.0 - max(0.0, p95_g - 5.0) * 1.4 - max(0.0, max_g - 12.0) * 0.9 - frac * 180.0, 0.0, 100.0))
    passed = score >= 88.0 and severe_cnt == 0
    top = [asdict(f) for f in sorted(flaws, key=lambda x: x.worst_tile_ghost, reverse=True)[:10]]
    return DoubleExposureReport(
        ghost_score=round(score, 1),
        letter_grade=_score_to_letter(score),
        passed=passed,
        blended_frames_checked=len(flaws),
        ghost_frame_count=ghost_cnt,
        severe_ghost_frames=severe_cnt,
        max_tile_ghost=round(max_g, 2),
        p95_tile_ghost=round(p95_g, 2),
        max_tile_shift_px=round(max_sh, 2),
        top_flaws=top,
    )


def check_keyframe_hallucination(
    kf_rgb: np.ndarray,
    src_rgb: np.ndarray,
    *,
    tile: int = 96,
    de_thresh: float = 24.0,
) -> dict:
    """Detect hallucinated/invented objects in a generated keyframe vs tone-matched source.

    Tone-matches `src_rgb` globally to `kf_rgb` in LAB, blurs both to ignore fine film grain/lace,
    and checks the worst 96x96 tile Lab Delta-E. Catches invented objects (e.g. a hallucinated
    microphone in a close-up shot) automatically before propagation.
    """
    h, w = kf_rgb.shape[:2]
    src_r = cv2.resize(src_rgb, (w, h), interpolation=cv2.INTER_LANCZOS4) if src_rgb.shape[:2] != (h, w) else src_rgb
    hw, hh = w // 2, h // 2
    k_sm = cv2.GaussianBlur(cv2.resize(kf_rgb, (hw, hh), interpolation=cv2.INTER_AREA).astype(np.float32) / 255.0, (0, 0), 5.0)
    s_sm = cv2.GaussianBlur(cv2.resize(src_r, (hw, hh), interpolation=cv2.INTER_AREA).astype(np.float32) / 255.0, (0, 0), 5.0)
    lk = cv2.cvtColor(np.clip(k_sm, 0, 1), cv2.COLOR_RGB2LAB)
    ls = cv2.cvtColor(np.clip(s_sm, 0, 1), cv2.COLOR_RGB2LAB)
    # Global LAB match src -> kf so overall exposure/warmth differences don't trigger false alarms
    k_mu, k_sd = lk.reshape(-1, 3).mean(axis=0), np.maximum(lk.reshape(-1, 3).std(axis=0), 1e-3)
    s_mu, s_sd = ls.reshape(-1, 3).mean(axis=0), np.maximum(ls.reshape(-1, 3).std(axis=0), 1e-3)
    ls_m = (ls - s_mu) * np.clip(k_sd / s_sd, 0.75, 1.45) + k_mu
    de = np.sqrt(
        (lk[..., 0] - ls_m[..., 0]) ** 2
        + 0.7 * (lk[..., 1] - ls_m[..., 1]) ** 2
        + 0.7 * (lk[..., 2] - ls_m[..., 2]) ** 2
    ).astype(np.float32)
    th_h = max(16, tile // 2)
    # Ignore outer 6% overscan/vignette border where VHS transfers have dark head-switching bars
    mx_b, my_b = int(hw * 0.06), int(hh * 0.06)
    interior = np.zeros((hh, hw), dtype=np.float32)
    interior[my_b : hh - my_b, mx_b : hw - mx_b] = 1.0
    worst_de, box_h = _tile_max_and_box(de, interior, tile=th_h, stride=th_h // 2)
    box_full = [int(box_h[0] * w / hw), int(box_h[1] * h / hh), int(box_h[2] * w / hw), int(box_h[3] * h / hh)]
    return {
        "passed": bool(worst_de < de_thresh),
        "worst_tile_de": round(float(worst_de), 2),
        "p99_de": round(float(np.percentile(de, 99)), 2),
        "worst_box": box_full,
    }


@dataclass
class MotionFlowFlaw:
    frame: int
    time_s: float
    worst_tile_epe_px: float      # full-res px/frame velocity mismatch vs source RAFT flow!
    src_tile_speed_px: float      # how fast source actually moved in that tile
    out_tile_speed_px: float      # how fast output actually moved in that tile
    worst_tile_drift5: float      # 5-frame flow-tracked appearance drift excess vs source
    tile_box: list[int]           # [x0, y0, x1, y1]
    region_hint: str


@dataclass
class MotionFlowAuditReport:
    flow_fidelity_score: float    # 0..100
    letter_grade: str
    passed: bool
    frames_evaluated: int
    mean_epe_px: float
    p95_worst_tile_epe_px: float
    max_worst_tile_epe_px: float
    bad_flow_frame_count: int     # frames where a 64x64 tile has EPE > max(3.5 px, 0.35*speed + 2.5)
    p95_drift5_excess: float      # 5-frame slow-melt / dissolve excess above source
    max_drift5_excess: float
    top_flow_flaws: list[dict]
    top_drift5_flaws: list[dict]


def evaluate_motion_flow_fidelity(
    src_frames: list[np.ndarray],
    out_frames: list[np.ndarray],
    fl_prev_src: dict[int, np.ndarray],
    fl_prev_out: dict[int, np.ndarray],
    scene_ids: list[int],
    *,
    fl_next_src: dict[int, np.ndarray] | None = None,
    fps: float = 25.0,
    rois: dict[str, tuple[int, int, int, int]] | None = None,
    tile: int = 64,
) -> MotionFlowAuditReport:
    """Compare the ACTUAL optical flow of the restored output against the source optical flow (Flow EPE)
    PLUS 5-frame flow-tracked appearance drift to catch disappearing objects, teleporting mics,
    melted/lagging fingers, and slow crossfade dissolves that evade 1-frame jerk checks!

    Gates Flow EPE by `src` forward-backward flow validity (when `fl_next_src` is given) and non-flat
    image texture so noisy flat black shadows don't drown out real foreground motion flaws.
    """
    n = min(len(src_frames), len(out_frames))
    h, w = out_frames[0].shape[:2]
    sample_fl = next(iter(fl_prev_src.values()))
    hh, hw = sample_fl.shape[:2]
    sx, sy = w / float(hw), h / float(hh)
    tile_h = max(16, int(round(tile * hw / float(w))))
    stride_h = max(8, tile_h // 2)
    gx_h, gy_h = np.meshgrid(np.arange(hw, dtype=np.float32), np.arange(hh, dtype=np.float32))

    # Trim outer 4% border where VHS black edge / overscan creates noisy flow
    mb_x, mb_y = max(4, int(hw * 0.04)), max(4, int(hh * 0.04))
    border_h = np.zeros((hh, hw), dtype=np.float32)
    border_h[mb_y : hh - mb_y, mb_x : hw - mb_x] = 1.0

    src_h = [cv2.resize(f, (hw, hh), interpolation=cv2.INTER_AREA).astype(np.float32) for f in src_frames[:n]]
    out_h = [cv2.resize(f, (hw, hh), interpolation=cv2.INTER_AREA).astype(np.float32) for f in out_frames[:n]]

    mean_epes: list[float] = []
    worst_epes: list[float] = []
    drift5_list: list[float] = []
    flow_flaws: list[MotionFlowFlaw] = []
    drift5_flaws: list[dict] = []
    bad_cnt = 0

    for i in range(1, n):
        if scene_ids[i] != scene_ids[i - 1]:
            continue
        if i not in fl_prev_src or i not in fl_prev_out:
            continue

        fs = fl_prev_src[i].astype(np.float32)
        fo = fl_prev_out[i].astype(np.float32)
        dx_s, dy_s = fs[..., 0] * sx, fs[..., 1] * sy
        dx_o, dy_o = fo[..., 0] * sx, fo[..., 1] * sy

        epe = np.hypot(dx_o - dx_s, dy_o - dy_s).astype(np.float32)
        spd_s = np.hypot(dx_s, dy_s).astype(np.float32)
        spd_o = np.hypot(dx_o, dy_o).astype(np.float32)

        # Gate EPE by valid source flow (FB consistent) and visible texture (ignore featureless dark noise!)
        valid_h = border_h.copy()
        if fl_next_src is not None and (i - 1) in fl_next_src:
            fn_prev = fl_next_src[i - 1].astype(np.float32)
            rev = cv2.remap(fn_prev, gx_h + fs[..., 0], gy_h + fs[..., 1], cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
            fb_s = np.hypot((fs[..., 0] + rev[..., 0]) * sx, (fs[..., 1] + rev[..., 1]) * sy)
            valid_h *= (fb_s < 3.0).astype(np.float32)
        g_src = cv2.cvtColor(np.clip(src_h[i], 0, 255).astype(np.uint8), cv2.COLOR_RGB2GRAY).astype(np.float32)
        grad_s = np.hypot(cv2.Sobel(g_src, cv2.CV_32F, 1, 0, ksize=3), cv2.Sobel(g_src, cv2.CV_32F, 0, 1, ksize=3))
        tex_ok = (cv2.GaussianBlur(grad_s, (0, 0), 3.0) > 8.0).astype(np.float32)
        valid_h *= tex_ok

        if valid_h.mean() < 0.05:
            continue

        mean_epes.append(float(epe[valid_h > 0.5].mean()))
        w_epe, box_h = _tile_max_and_box(epe, valid_h, tile=tile_h, stride=stride_h)
        x0h, y0h, x1h, y1h = box_h
        sub_m = valid_h[y0h:y1h, x0h:x1h] > 0.5
        s_spd = float(spd_s[y0h:y1h, x0h:x1h][sub_m].mean()) if sub_m.any() else 0.0
        o_spd = float(spd_o[y0h:y1h, x0h:x1h][sub_m].mean()) if sub_m.any() else 0.0
        box_full = [int(round(x0h * sx)), int(round(y0h * sy)), int(round(x1h * sx)), int(round(y1h * sy))]

        # 5-frame flow-tracked drift excess: trace i -> i-5 using src flow and compare |out[i]-warp(out[i-5])| vs src!
        d5_val = 0.0
        if i >= 5 and all(scene_ids[k] == scene_ids[i] and k in fl_prev_src for k in range(i - 4, i + 1)):
            mx, my = gx_h.copy(), gy_h.copy()
            for k in range(i, i - 5, -1):
                fk = fl_prev_src[k].astype(np.float32)
                ux, uy = gx_h + fk[..., 0], gy_h + fk[..., 1]
                mx = cv2.remap(mx, ux, uy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
                my = cv2.remap(my, ux, uy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
            in_b = ((mx >= 2) & (mx <= hw - 3) & (my >= 2) & (my <= hh - 3)).astype(np.float32) * valid_h
            o5_w = cv2.remap(out_h[i - 5], mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
            s5_w = cv2.remap(src_h[i - 5], mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
            do5 = np.abs(cv2.GaussianBlur(out_h[i], (0, 0), 2.5) - cv2.GaussianBlur(o5_w, (0, 0), 2.5)).mean(axis=2)
            ds5 = np.abs(cv2.GaussianBlur(src_h[i], (0, 0), 2.5) - cv2.GaussianBlur(s5_w, (0, 0), 2.5)).mean(axis=2)
            excess5 = np.maximum(0.0, do5 - 1.25 * ds5 - 2.0).astype(np.float32)
            d5_val, d5_box_h = _tile_max_and_box(excess5, in_b, tile=tile_h, stride=stride_h)
            drift5_list.append(d5_val)
            if d5_val > 6.0:
                d5_box_full = [int(round(d5_box_h[0] * sx)), int(round(d5_box_h[1] * sy)), int(round(d5_box_h[2] * sx)), int(round(d5_box_h[3] * sy))]
                drift5_flaws.append({
                    "frame": i,
                    "time_s": round(i / max(fps, 1.0), 2),
                    "worst_tile_drift5_excess": round(d5_val, 2),
                    "tile_box": d5_box_full,
                    "region_hint": _hint_region(d5_box_full, rois or {}),
                })

        worst_epes.append(w_epe)
        if w_epe > max(4.0, 0.30 * s_spd + 2.5):
            bad_cnt += 1

        flow_flaws.append(
            MotionFlowFlaw(
                frame=i,
                time_s=round(i / max(fps, 1.0), 2),
                worst_tile_epe_px=round(w_epe, 2),
                src_tile_speed_px=round(s_spd, 2),
                out_tile_speed_px=round(o_spd, 2),
                worst_tile_drift5=round(d5_val, 2),
                tile_box=box_full,
                region_hint=_hint_region(box_full, rois or {}),
            )
        )

    eval_n = max(1, len(worst_epes))
    m_epe = float(np.mean(mean_epes)) if mean_epes else 0.0
    p95_epe = float(np.percentile(worst_epes, 95)) if worst_epes else 0.0
    max_epe = float(np.max(worst_epes)) if worst_epes else 0.0
    p95_d5 = float(np.percentile(drift5_list, 95)) if drift5_list else 0.0
    max_d5 = float(np.max(drift5_list)) if drift5_list else 0.0
    bad_frac = bad_cnt / float(eval_n)

    # Strict score: penalizes high worst-tile EPE, bad-flow frame fraction, AND 5-frame melt/dissolve drift!
    score = float(np.clip(
        100.0
        - max(0.0, p95_epe - 2.5) * 6.0
        - max(0.0, max_epe - 5.0) * 1.5
        - bad_frac * 140.0
        - max(0.0, p95_d5 - 4.0) * 3.5,
        0.0, 100.0,
    ))
    passed = score >= 85.0 and bad_frac <= 0.06 and p95_epe <= 4.5 and p95_d5 <= 7.0

    top_fl = [asdict(f) for f in sorted(flow_flaws, key=lambda x: x.worst_tile_epe_px, reverse=True)[:12]]
    top_d5 = sorted(drift5_flaws, key=lambda x: x["worst_tile_drift5_excess"], reverse=True)[:12]

    return MotionFlowAuditReport(
        flow_fidelity_score=round(score, 1),
        letter_grade=_score_to_letter(score),
        passed=passed,
        frames_evaluated=eval_n,
        mean_epe_px=round(m_epe, 2),
        p95_worst_tile_epe_px=round(p95_epe, 2),
        max_worst_tile_epe_px=round(max_epe, 2),
        bad_flow_frame_count=bad_cnt,
        p95_drift5_excess=round(p95_d5, 2),
        max_drift5_excess=round(max_d5, 2),
        top_flow_flaws=top_fl,
        top_drift5_flaws=top_d5,
    )


def detect_video_superposition_ghosts(
    out_frames: list[np.ndarray],
    fl_prev_src: dict[int, np.ndarray],
    fl_next_src: dict[int, np.ndarray],
    scene_ids: list[int],
    *,
    fps: float = 25.0,
    horizon: int = 10,
    step: int = 2,
    tile: int = 64,
    rois: dict[str, tuple[int, int, int, int]] | None = None,
) -> dict:
    """Black-box mathematical double-exposure detector (catches 2 noses, 2 fingers, 2 mics on ANY finished MP4!).

    Warps `out[t - horizon]` and `out[t + horizon]` onto `t` along FB-verified source optical flow.
    A genuine double exposure (e.g. 50/50 blend of two misaligned poses/noses/fingers) sits right at
    the midpoint `0.5 * (A + B)` while `A` and `B` disagree strongly (`|A - B| > 22`).
    A clean single frame matches either `A` or `B` and has ~0 superposition ghost score.
    """
    n = len(out_frames)
    if n < 2 * horizon + 3:
        return {"score": 100.0, "letter_grade": "A+", "passed": True, "ghost_frames": 0, "max_tile_ghost": 0.0, "top_flaws": []}

    h, w = out_frames[0].shape[:2]
    sample_fl = next(iter(fl_prev_src.values()))
    hh, hw = sample_fl.shape[:2]
    sx, sy = w / float(hw), h / float(hh)
    gx_h, gy_h = np.meshgrid(np.arange(hw, dtype=np.float32), np.arange(hh, dtype=np.float32))
    out_h = [cv2.resize(f, (hw, hh), interpolation=cv2.INTER_AREA).astype(np.float32) for f in out_frames]
    tile_h = max(16, int(round(tile * hw / float(w))))
    stride_h = max(8, tile_h // 2)

    mb_x, mb_y = max(4, int(hw * 0.04)), max(4, int(hh * 0.04))
    border_h = np.zeros((hh, hw), dtype=np.float32)
    border_h[mb_y : hh - mb_y, mb_x : hw - mb_x] = 1.0

    def _trace_pair(t_src: int, t_dst: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        mx, my = gx_h.copy(), gy_h.copy()
        ok = np.ones((hh, hw), dtype=np.float32)
        if t_src < t_dst:
            for k in range(t_dst, t_src, -1):
                fl = fl_prev_src[k].astype(np.float32)
                fl_r = fl_next_src[k - 1].astype(np.float32)
                ux, uy = gx_h + fl[..., 0], gy_h + fl[..., 1]
                rev = cv2.remap(fl_r, ux, uy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
                fb = np.hypot((fl[..., 0] + rev[..., 0]) * sx, (fl[..., 1] + rev[..., 1]) * sy)
                ok = cv2.remap(ok, ux, uy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=0.0) * (fb < 3.0).astype(np.float32)
                mx = cv2.remap(mx, ux, uy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
                my = cv2.remap(my, ux, uy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        else:
            for k in range(t_dst, t_src):
                fl = fl_next_src[k].astype(np.float32)
                fl_r = fl_prev_src[k + 1].astype(np.float32)
                ux, uy = gx_h + fl[..., 0], gy_h + fl[..., 1]
                rev = cv2.remap(fl_r, ux, uy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
                fb = np.hypot((fl[..., 0] + rev[..., 0]) * sx, (fl[..., 1] + rev[..., 1]) * sy)
                ok = cv2.remap(ok, ux, uy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=0.0) * (fb < 3.0).astype(np.float32)
                mx = cv2.remap(mx, ux, uy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
                my = cv2.remap(my, ux, uy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        in_b = ((mx >= 2) & (mx <= hw - 3) & (my >= 2) & (my <= hh - 3)).astype(np.float32)
        return mx, my, ok * in_b

    flaws = []
    vals = []
    for t in range(horizon, n - horizon, step):
        if scene_ids[t - horizon] != scene_ids[t] or scene_ids[t + horizon] != scene_ids[t]:
            continue
        if any(k not in fl_prev_src or (k - 1) not in fl_next_src for k in range(t - horizon + 1, t + horizon + 1)):
            continue
        mx_p, my_p, ok_p = _trace_pair(t - horizon, t)
        mx_n, my_n, ok_n = _trace_pair(t + horizon, t)
        valid = (ok_p > 0.5) & (ok_n > 0.5) & (border_h > 0.5)
        if valid.mean() < 0.05:
            continue
        a = cv2.remap(out_h[t - horizon], mx_p, my_p, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        b = cv2.remap(out_h[t + horizon], mx_n, my_n, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        c = out_h[t]
        da = np.abs(c - a).mean(axis=2)
        db = np.abs(c - b).mean(axis=2)
        dmid = np.abs(c - 0.5 * (a + b)).mean(axis=2)
        dab = np.abs(a - b).mean(axis=2)
        ghost_px = (np.maximum(0.0, np.minimum(da, db) - dmid) * (dab > 22.0).astype(np.float32) * valid.astype(np.float32)).astype(np.float32)
        wg, box_h = _tile_max_and_box(ghost_px, valid.astype(np.float32), tile=tile_h, stride=stride_h)
        vals.append(wg)
        if wg >= 3.5:
            box_full = [int(round(box_h[0] * sx)), int(round(box_h[1] * sy)), int(round(box_h[2] * sx)), int(round(box_h[3] * sy))]
            flaws.append({
                "frame": t,
                "time_s": round(t / max(fps, 1.0), 2),
                "worst_tile_superposition": round(wg, 2),
                "tile_box": box_full,
                "region_hint": _hint_region(box_full, rois or {}),
            })

    max_g = float(max(vals)) if vals else 0.0
    p95_g = float(np.percentile(vals, 95)) if vals else 0.0
    ghost_cnt = len(flaws)
    severe_cnt = sum(1 for f in flaws if f["worst_tile_superposition"] >= 6.0)
    frac = ghost_cnt / float(max(1, len(vals)))
    score = float(np.clip(100.0 - max(0.0, p95_g - 2.0) * 9.0 - max(0.0, max_g - 4.0) * 5.0 - frac * 150.0, 0.0, 100.0))
    passed = score >= 88.0 and severe_cnt == 0
    return {
        "score": round(score, 1),
        "letter_grade": _score_to_letter(score),
        "passed": passed,
        "frames_checked": len(vals),
        "ghost_frames": ghost_cnt,
        "severe_ghost_frames": severe_cnt,
        "p95_tile_ghost": round(p95_g, 2),
        "max_tile_ghost": round(max_g, 2),
        "top_flaws": sorted(flaws, key=lambda x: x["worst_tile_superposition"], reverse=True)[:10],
    }
