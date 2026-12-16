"""Unit tests for video_audio_cleaner.faces core math (likeness, cannot-link clustering, MTF PSF, color)."""
from __future__ import annotations

import numpy as np
import pytest

from video_audio_cleaner.faces.likeness import calibrate_score, score_frame, still_parity_ceiling


def test_likeness_calibration_boundaries():
    # Below floor -> rejected (<50)
    score, ok = calibrate_score(0.25, 0.20, s_floor=0.35, s_ceil=0.70)
    assert not ok and 0 <= score < 50

    # Negative impostor margin -> rejected even with high s_eff
    score, ok = calibrate_score(0.75, -0.05, s_floor=0.35, s_ceil=0.70)
    assert not ok and score < 50

    # At floor with positive margin -> exactly 50, accepted
    score, ok = calibrate_score(0.35, 0.10, s_floor=0.35, s_ceil=0.70)
    assert ok and score == 50

    # At still-photo parity ceiling -> 95, accepted
    score, ok = calibrate_score(0.70, 0.25, s_floor=0.35, s_ceil=0.70)
    assert ok and score == 95

    # Monotonic increase above ceiling up to 100
    score_hi, ok_hi = calibrate_score(0.95, 0.40, s_floor=0.35, s_ceil=0.70)
    assert ok_hi and 96 <= score_hi <= 100


def test_score_frame_rejects_wrong_identity_and_rescues_pose():
    rng = np.random.default_rng(7)
    p1 = rng.normal(size=512).astype(np.float32)
    p1 /= np.linalg.norm(p1)
    p2 = rng.normal(size=512).astype(np.float32)
    p2 /= np.linalg.norm(p2)

    # Wrong swap vector (matches p2 instead of p1) -> automatically rejected
    fl_bad = score_frame(
        e_rest=p2,
        e_orig=p1 * 0.5 + rng.normal(scale=0.1, size=512).astype(np.float32),
        person_match_vec=p1,
        person_stills=[(p1, 0.0, "a.jpg")],
        other_match_vecs=[p2],
        frame_yaw=0.0,
        intra_sim_mean=0.72,
    )
    assert not fl_bad.accepted
    assert fl_bad.likeness < 50
    assert fl_bad.margin_imp < 0

    # Pose-matched still rescue: profile still matches closely even if frontal mean is moderate
    profile_still = (0.55 * p1 + 0.83 * rng.normal(size=512).astype(np.float32))
    profile_still /= np.linalg.norm(profile_still)
    e_rest = 0.85 * profile_still + 0.15 * p1
    e_rest /= np.linalg.norm(e_rest)
    fl_pose = score_frame(
        e_rest=e_rest,
        e_orig=0.4 * p1 + 0.6 * profile_still,
        person_match_vec=p1,
        person_stills=[(p1, 0.0, "front.jpg"), (profile_still, 65.0, "profile.jpg")],
        other_match_vecs=[p2],
        frame_yaw=60.0,
        intra_sim_mean=0.72,
    )
    assert fl_pose.accepted
    assert fl_pose.closest_still_file == "profile.jpg"
    assert fl_pose.s_pose > fl_pose.s_mean
    assert fl_pose.likeness >= 75


def test_still_parity_ceiling_clips_safely():
    assert still_parity_ceiling(None) == pytest.approx(0.70)
    assert still_parity_ceiling(0.40) == pytest.approx(0.62)
    assert still_parity_ceiling(0.95) == pytest.approx(0.78)
    assert still_parity_ceiling(0.73) == pytest.approx(0.73)


def test_cannot_link_and_mtf_and_preconditioning():
    cv2 = pytest.importorskip("cv2")
    from video_audio_cleaner.faces.adapters.enhancers import clean_lower_face, mouth_evidence
    from video_audio_cleaner.faces.color import apply_mtf_and_motion_psf
    from video_audio_cleaner.faces.stages.s0_gallery import StillFace, cluster_faces_cannot_link

    # 1) Transitive same-photo cannot-link: two identical embeddings in SAME photo MUST NOT merge
    v = np.ones(512, dtype=np.float32)
    v /= np.linalg.norm(v)
    f1 = StillFace("p0_f0", "p0", "/a.jpg", "a.jpg", 0, [0, 0, 100, 100], [[0, 0]] * 5, 0.9, 100, 0, 0, 0, 100, "", v, v)
    f2 = StillFace("p0_f1", "p0", "/a.jpg", "a.jpg", 0, [100, 0, 200, 100], [[0, 0]] * 5, 0.9, 100, 0, 0, 0, 100, "", v, v)
    f3 = StillFace("p1_f0", "p1", "/b.jpg", "b.jpg", 0, [0, 0, 100, 100], [[0, 0]] * 5, 0.9, 100, 0, 0, 0, 100, "", v, v)
    clusters, maybe_same, _ = cluster_faces_cannot_link([f1, f2, f3], link_min=0.45, maybe_same_min=0.35)
    assert len(clusters) == 2
    assert any(m["blocked_by_shared_photos"] == ["a.jpg"] for m in maybe_same)

    # 2) clean_lower_face keeps eyes/brows (y < 270) bit-identical while smoothing chin noise
    rng = np.random.default_rng(42)
    noisy = rng.uniform(0.3, 0.7, size=(512, 512, 3)).astype(np.float32)
    cleaned = clean_lower_face(noisy)
    assert np.allclose(noisy[:270], cleaned[:270], atol=1e-6)
    assert float(cleaned[360:460, 180:330].std()) < float(noisy[360:460, 180:330].std())

    # 3) mouth_evidence discriminates horizontal lip edge vs uniform/noisy texture
    lip = np.full((512, 512, 3), 0.5, dtype=np.float32)
    cv2.line(lip, (215, 372), (295, 372), (0.1, 0.1, 0.1), 5)
    assert mouth_evidence(lip) > 1.30
    assert mouth_evidence(noisy) < 1.15

    # 4) Frame-space MTF PSF blurs a 100px face MORE strongly in crop space than a 200px face
    sharp_crop = np.zeros((512, 512, 3), dtype=np.float32)
    sharp_crop[::4, :] = 1.0
    blur_small = apply_mtf_and_motion_psf(sharp_crop, face_w_frame=100.0, sharpness_t=50.0, sharpness_p95=150.0)
    blur_large = apply_mtf_and_motion_psf(sharp_crop, face_w_frame=200.0, sharpness_t=50.0, sharpness_p95=150.0)
    assert float(blur_small.std()) < float(blur_large.std())


def test_anchor_primary_guards():
    pytest.importorskip("cv2")
    pytest.importorskip("torch")
    from video_audio_cleaner.faces.workers.propagate_flow import (
        _jacobian_quality,
        _motion_gated_appearance_confidence,
    )

    # Identity map has Jacobian det == 1.0 -> quality == 1.0 everywhere inside border
    h, w = 128, 128
    gx, gy = np.meshgrid(np.arange(w, dtype=np.float32), np.arange(h, dtype=np.float32))
    q_id = _jacobian_quality(gx, gy)
    assert float(q_id[10:-10, 10:-10].mean()) > 0.99

    # Stretched taffy map (3.5x horizontal stretch) -> quality drops near 0
    q_stretch = _jacobian_quality(gx * 3.5, gy)
    assert float(q_stretch[10:-10, 10:-10].mean()) < 0.05

    # Motion-gated appearance guard: stationary bright white dress vs slightly greenish tape
    # (disp_mag == 0) MUST keep confidence ~ 1.0 (no greenish holes poked into static dress!)
    white_dress = np.full((h, w, 3), 245.0, dtype=np.float32)
    greenish_tape = np.stack([np.full((h, w), 220.0), np.full((h, w), 228.0), np.full((h, w), 195.0)], axis=-1).astype(np.float32)
    static_disp = np.zeros((h, w), dtype=np.float32)
    c_static = _motion_gated_appearance_confidence(white_dress, greenish_tape, static_disp, thresh_de=18.0)
    assert float(c_static[16:-16, 16:-16].mean()) > 0.95

    # Dark sleeve misplaced onto bright shirt with motion -> confidence drops near 0
    dark_sleeve = np.full((h, w, 3), 25.0, dtype=np.float32)
    moving_disp = np.full((h, w), 25.0, dtype=np.float32)
    c_bad = _motion_gated_appearance_confidence(dark_sleeve, white_dress, moving_disp, thresh_de=18.0)
    assert float(c_bad[16:-16, 16:-16].mean()) < 0.05


def test_temporal_smoothness_grader_catches_localized_flicker():
    """Grader must award A+ to crisp smooth motion and fail localized 64x64 patch flicker."""
    pytest.importorskip("cv2")
    from video_audio_cleaner.faces.metrics import evaluate_temporal_smoothness

    h, w, n = 192, 192, 12
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    base_src = np.stack([
        120 + 20 * np.sin(xx / 18.0),
        120 + 20 * np.cos(yy / 18.0),
        120 + 10 * np.sin((xx + yy) / 20.0),
    ], axis=-1).clip(0, 255).astype(np.uint8)
    # Sharper texture for restored output
    base_out = np.stack([
        120 + 35 * np.sin(xx / 5.0),
        120 + 35 * np.cos(yy / 5.0),
        120 + 20 * np.sin((xx + yy) / 6.0),
    ], axis=-1).clip(0, 255).astype(np.uint8)

    src_frames = [base_src.copy() for _ in range(n)]
    smooth_out = [base_out.copy() for _ in range(n)]
    flicker_out = [base_out.copy() for _ in range(n)]
    # Inject localized 64x64 flicker (e.g. jumping finger) on alternating frames
    for i in range(1, n - 1, 2):
        flicker_out[i][64:128, 64:128] = 240

    zero_fl = np.zeros((h, w, 2), dtype=np.float32)
    fl_prev = {i: zero_fl for i in range(1, n)}
    fl_next = {i: zero_fl for i in range(0, n - 1)}
    sids = [0] * n
    rois = {"finger": (64, 64, 128, 128)}

    rep_good = evaluate_temporal_smoothness(src_frames, smooth_out, fl_prev, fl_next, sids, rois=rois)
    assert rep_good.passed is True
    assert rep_good.overall_score >= 95.0
    assert rep_good.letter_grade == "A+"

    rep_bad = evaluate_temporal_smoothness(src_frames, flicker_out, fl_prev, fl_next, sids, rois=rois)
    assert rep_bad.passed is False
    assert rep_bad.overall_score < 70.0
    assert rep_bad.abrupt_frame_count >= 5
    assert rep_bad.top_spikes[0]["region_hint"] == "finger"


def test_flashvsr_geometry_wb_and_stabilizer():
    """Verify aspect-matched FlashVSR sizing, global WB shift, and camera stabilizer."""
    pytest.importorskip("cv2")
    pytest.importorskip("torch")
    from video_audio_cleaner.faces.workers.flashvsr_nonface import (
        apply_global_wb_shift,
        compute_aspect_matched_pre_dims,
        compute_global_wb_shift,
        stabilize_camera_sequence,
    )

    pre_w, pre_h, sw, sh, tw, th = compute_aspect_matched_pre_dims(784, 608)
    assert sw == pre_w * 4 and sh == pre_h * 4
    assert tw % 128 == 0 and th % 128 == 0
    assert abs((sw / sh) - (784 / 608)) < 0.01

    # Synthetic green-cast clip should yield positive LAB a* neutralization shift
    green_clip = np.full((12, 64, 64, 3), [175, 205, 185], dtype=np.uint8)
    da, db = compute_global_wb_shift(green_clip)
    assert da > 1.0
    fixed = apply_global_wb_shift(green_clip, da, db)
    assert fixed.shape == green_clip.shape and fixed.dtype == np.uint8

    # Synthetic jittering textured clip should have acceleration reduced by stabilizer
    rng = np.random.default_rng(7)
    base = np.zeros((160, 200, 3), dtype=np.uint8)
    for _ in range(80):
        x, y = int(rng.integers(15, 185)), int(rng.integers(15, 145))
        base[y - 3 : y + 4, x - 3 : x + 4] = rng.integers(80, 255, size=3)
    shaky = []
    for i in range(20):
        dx = 5.0 if i % 2 == 0 else -5.0
        dy = -4.0 if i % 2 == 0 else 4.0
        M = np.array([[1.0, 0.0, dx], [0.0, 1.0, dy]], dtype=np.float32)
        import cv2
        shaky.append(cv2.warpAffine(base, M, (200, 160), borderMode=cv2.BORDER_REFLECT_101))
    shaky_arr = np.stack(shaky, axis=0)
    stab_arr, info = stabilize_camera_sequence(shaky_arr, [(0, 20)], sigma=3.0)
    assert stab_arr.shape == shaky_arr.shape
    assert info["accel_before"] > 5.0
    assert info["accel_after"] < info["accel_before"] * 0.4
