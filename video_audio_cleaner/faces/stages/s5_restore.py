"""Stage 5: Face restoration, Likeness Safety Gate, and Photochemical/Remake Paste-Back.

Supports benchmarking and production rendering across swappers (`hyperswap_1b_256`, `inswapper_128`)
and enhancers (`codeformer`, `gfpgan_v14`), on top of either `clean.mov` (photochemical) or
any Stage 4b non-face reconstructed base video (`seedvr2_multiframe`, `flux3_keyframe_remake`).
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Optional

import cv2
import numpy as np

from ..adapters.crop_align import estimate_affine, paste_back, warp_face, warp_with_matrix
from ..adapters.embedders import ArcFaceEmbedder
from ..adapters.enhancers import FaceEnhancer, clean_lines, clean_lower_face, mouth_keep_weight
from ..adapters.masks import FaceMasker
from ..adapters.swappers import FaceSwapper
from ..color import apply_mtf_and_motion_psf, match_lab_clamped, relight_from_remake
from ..likeness import score_frame
from .s1_clean import _write_video_ffmpeg


def _read_video_rgb(path: Path) -> list[np.ndarray]:
    cap = cv2.VideoCapture(str(path))
    frames = []
    while True:
        ok, bgr = cap.read()
        if not ok:
            break
        frames.append(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB))
    cap.release()
    return frames


def _temporal_3tap(crops: list[np.ndarray], ears: list[float]) -> list[np.ndarray]:
    """Motion- and EAR-blink-gated 3-tap temporal filter [0.2, 0.6, 0.2] in aligned 512 space."""
    n = len(crops)
    if n < 3:
        return crops
    out = [crops[0].copy()]
    for i in range(1, n - 1):
        c0, c1, c2 = crops[i - 1], crops[i], crops[i + 1]
        # Protect fast motion / talking / blinks by reducing temporal weight where pixel diff is large
        diff = 0.5 * (np.abs(c1 - c0).mean(axis=2) + np.abs(c1 - c2).mean(axis=2))
        w_nb = 0.20 * np.clip(1.0 - (diff - 0.03) / 0.08, 0.0, 1.0)
        # Blink protection: if EAR changes rapidly around frame i, disable temporal blend over eyes
        if abs(ears[i] - ears[i - 1]) > 0.05 or abs(ears[i] - ears[i + 1]) > 0.05:
            w_nb[190:290, 140:372] = 0.0
        w = w_nb[..., None].astype(np.float32)
        blended = (1.0 - 2.0 * w) * c1 + w * (c0 + c2)
        out.append(np.clip(blended, 0.0, 1.0).astype(np.float32))
    out.append(crops[-1].copy())
    return out


def _bridge_and_ramp_acceptance(accepted: list[bool], ramp_frames: int = 4) -> list[float]:
    """Bridge isolated 1-2 frame dips and ramp paste-back alpha smoothly over ramp_frames."""
    n = len(accepted)
    if n == 0:
        return []
    acc = list(accepted)
    # Bridge 1-2 frame isolated drops flanked by accepted frames
    for i in range(1, n - 1):
        if not acc[i] and acc[i - 1] and acc[i + 1]:
            acc[i] = True
    for i in range(1, n - 2):
        if not acc[i] and not acc[i + 1] and acc[i - 1] and acc[i + 2]:
            acc[i] = True
            acc[i + 1] = True

    alpha = [1.0 if a else 0.0 for a in acc]
    if ramp_frames > 1:
        k = np.ones(ramp_frames, dtype=np.float32) / float(ramp_frames)
        sm = np.convolve(np.pad(alpha, (ramp_frames // 2, ramp_frames - 1 - ramp_frames // 2), mode="edge"), k, mode="valid")
        # Strictly zero out frames that were genuinely rejected (outside bridged dips)
        alpha = [float(sm[i]) if acc[i] else 0.0 for i in range(n)]
    return alpha


def run_stage5_restore(
    timeline: dict,
    analysis: dict,
    gallery: dict,
    gallery_dir: Path,
    out_dir: Path,
    *,
    base_video_path: Optional[Path] = None,
    swapper_id: str = "hyperswap_1b_256",
    enhancer_id: str = "codeformer",
    fidelity: float = 0.82,
    gallery_blend: float = 0.85,
    restore_min_sim: float = 0.35,
    restore_max_fail: float = 0.35,
    relight_mode: bool = False,
    sharp_base: bool = False,
    save_tri_crops: bool = True,
) -> dict:
    """Restore matched face tracks onto base_video_path (or clean.mov) and emit likeness report."""
    t0 = time.time()
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    tri_dir = out_dir / "tri_crops"
    if save_tri_crops:
        tri_dir.mkdir(exist_ok=True)

    clean_path = Path(timeline["clean_2x_path"])
    base_path = Path(base_video_path) if base_video_path else clean_path
    clean_frames = _read_video_rgb(clean_path)
    base_frames = _read_video_rgb(base_path) if base_path != clean_path else [f.copy() for f in clean_frames]
    if len(base_frames) != len(clean_frames):
        raise RuntimeError(f"Base video frame count ({len(base_frames)}) != clean.mov ({len(clean_frames)})")

    # Resize base frames to exact 2x clean geometry if needed
    h2, w2 = clean_frames[0].shape[:2]
    out_frames = [
        (cv2.resize(f, (w2, h2), interpolation=cv2.INTER_LANCZOS4) if f.shape[:2] != (h2, w2) else f).astype(np.float32) / 255.0
        for f in base_frames
    ]

    emb_data = np.load(gallery_dir / "embeddings.npz")
    people_by_id = {p["person_id"]: p for p in gallery["people"]}
    match_vecs = {pid: emb_data[f"match_{pid}"] for pid in people_by_id}
    swap_vecs = {pid: emb_data[f"swap_{pid}"] for pid in people_by_id}
    all_still_match = emb_data["match_embs"]
    maybe_same_pairs = {(m["person_a"], m["person_b"]) for m in gallery.get("maybe_same", [])}
    maybe_same_pairs |= {(b, a) for a, b in maybe_same_pairs}

    swapper = FaceSwapper(swapper_id)
    enhancer = FaceEnhancer(enhancer_id)
    masker = FaceMasker()
    verifier = ArcFaceEmbedder("glintr100", grayscale=True)

    # Global P95 sharpness across all detected faces in the slice (absolute MTF reference)
    all_sharps = [fr["sharpness"] for tr in analysis["tracks"] for fr in tr["frames"] if fr["sharpness"] > 0]
    sharpness_p95 = float(np.percentile(all_sharps, 95)) if all_sharps else 120.0

    per_track_reports = []
    total_face_frames = 0
    total_accepted = 0
    total_rejected = 0
    rejected_tracks = 0
    all_accepted_likeness: list[int] = []

    for tr in analysis["tracks"]:
        pid = tr.get("person_id")
        if not pid or pid not in people_by_id:
            continue
        pinfo = people_by_id[pid]
        source_latent = swapper.prepare_source_embedding(swap_vecs[pid])
        person_stills = [
            (all_still_match[f["face_index"]], float(f["yaw"]), f["filename"])
            for f in pinfo["faces"]
            if not f.get("outlier")
        ]
        other_vecs = [
            vec for qid, vec in match_vecs.items()
            if qid != pid and (pid, qid) not in maybe_same_pairs
        ]

        # Phase A: Generate aligned 512x512 restored crops for every frame in the track
        t_frames = tr["frames"]
        restored_512s: list[np.ndarray] = []
        orig_512s: list[np.ndarray] = []
        base_512s: list[np.ndarray] = []
        M_512s: list[np.ndarray] = []
        ears: list[float] = []
        mouth_ws: list[float] = []

        for fr in t_frames:
            fi = fr["frame"]
            kps = np.array(fr["kps"], dtype=np.float32)
            src_rgb_u8 = clean_frames[fi]
            src_rgb = src_rgb_u8.astype(np.float32) / 255.0
            base_rgb = out_frames[fi]

            orig_512, M_512 = warp_face(src_rgb, kps, "ffhq_512")
            base_512 = warp_with_matrix(base_rgb, M_512, 512)

            # 1) Swap in swapper's native space (256 or 128), then project cleanly into 512 FFHQ space
            swapped_s, M_s = swapper.swap_in_frame(src_rgb, kps, source_latent)
            # Map swapper crop -> FFHQ 512 via exact affine composition M_512 @ inv(M_s)
            M_s3 = np.vstack([M_s, [0, 0, 1]])
            M_512_3 = np.vstack([M_512, [0, 0, 1]])
            M_s_to_512 = (M_512_3 @ np.linalg.inv(M_s3))[:2].astype(np.float32)
            swapped_512 = cv2.warpAffine(swapped_s, M_s_to_512, (512, 512), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
            # Keep background outside swapper crop as original 512 crop before enhancement
            in_swap = cv2.warpAffine(np.ones(swapped_s.shape[:2], np.float32), M_s_to_512, (512, 512), flags=cv2.INTER_LINEAR)
            in_swap = cv2.GaussianBlur(cv2.erode(in_swap, np.ones((15, 15), np.uint8)), (0, 0), 8)[..., None]
            pre_512 = np.clip(orig_512 * (1.0 - in_swap) + swapped_512 * in_swap, 0.0, 1.0)

            # 2) Pre-enhancement crop conditioning (adapted from colorize_pictures_v2)
            mw = mouth_keep_weight(orig_512)
            pre_512, _ = clean_lines(pre_512)
            pre_512 = clean_lower_face(pre_512)

            # 3) Enhance with CodeFormer or GFPGAN v1.4
            enh_512 = enhancer.enhance(pre_512, fidelity=fidelity)
            if gallery_blend < 0.999:
                enh_512 = np.clip(enh_512 * gallery_blend + orig_512 * (1.0 - gallery_blend), 0.0, 1.0)

            restored_512s.append(enh_512)
            orig_512s.append(orig_512)
            base_512s.append(base_512)
            M_512s.append(M_512)
            ears.append(float(fr.get("ear", 0.30)))
            mouth_ws.append(mw)

        # 4) Motion- & blink-gated 3-tap temporal filter in aligned 512 space
        restored_512s = _temporal_3tap(restored_512s, ears)

        # 5) Post-Enhancement Grayscale-Normalized Likeness Scoring & Safety Gate
        # Map FFHQ 512 -> ArcFace 112 via fixed exact affine transform
        M_512_to_112, _ = estimate_affine(
            np.array([[192.98138, 239.94708], [318.90277, 240.19360], [256.63416, 314.01935],
                      [201.26117, 371.41043], [313.08905, 371.15118]], dtype=np.float32),
            "arcface_112",
        )
        frame_likeness_list = []
        accepted_flags = []
        for idx_f, fr in enumerate(t_frames):
            r112 = cv2.warpAffine(restored_512s[idx_f], M_512_to_112, (112, 112), flags=cv2.INTER_AREA)
            o112 = cv2.warpAffine(orig_512s[idx_f], M_512_to_112, (112, 112), flags=cv2.INTER_AREA)
            e_rest = verifier.embed_crop112(r112)
            e_orig = verifier.embed_crop112(o112)
            fl = score_frame(
                e_rest,
                e_orig,
                match_vecs[pid],
                person_stills,
                other_vecs,
                frame_yaw=float(fr["yaw"]),
                intra_sim_mean=pinfo.get("intra_sim_mean"),
                s_floor=restore_min_sim,
            )
            frame_likeness_list.append(fl)
            accepted_flags.append(fl.accepted)

        fail_rate = sum(1 for a in accepted_flags if not a) / max(1, len(accepted_flags))
        track_cancelled = fail_rate > restore_max_fail
        alphas = [0.0] * len(t_frames) if track_cancelled else _bridge_and_ramp_acceptance(accepted_flags, ramp_frames=4)
        if track_cancelled:
            rejected_tracks += 1

        # Phase B: Photochemical / Remake-Integrated Paste-Back
        centers = [np.array(fr["kps"], dtype=np.float32).mean(axis=0) for fr in t_frames]
        for idx_f, fr in enumerate(t_frames):
            fi = fr["frame"]
            total_face_frames += 1
            a_scale = alphas[idx_f]
            if a_scale <= 0.001:
                total_rejected += 1
                continue
            total_accepted += 1
            all_accepted_likeness.append(frame_likeness_list[idx_f].likeness)

            mask_512, _ = masker.build_blend_mask(
                orig_512s[idx_f],
                erode_px=6,
                feather_px=12,
                mouth_keep_weight=mouth_ws[idx_f],
            )
            # Color match + low-freq L* lock (or remake broad lighting transfer)
            colored = match_lab_clamped(
                restored_512s[idx_f],
                base_512s[idx_f],
                mask_512,
                std_clamp=(0.7, 1.4),
                luma_lock_sigma=48.0 if not relight_mode else 0.0,
            )
            if relight_mode:
                colored = relight_from_remake(colored, base_512s[idx_f], mask_512, light_scale=0.16, clarity=0.22)

            # Frame-space MTF + directional motion blur PSF (relaxed when surrounding frame was crispened by remake/SeedVR2)
            vel = (0.0, 0.0)
            if 0 < idx_f < len(t_frames) - 1:
                dxy = 0.5 * (centers[idx_f + 1] - centers[idx_f - 1])
                vel = (float(dxy[0]), float(dxy[1]))
            sigma_range = (0.20, 0.85) if sharp_base else (0.35, 1.80)
            matched = apply_mtf_and_motion_psf(
                colored,
                face_w_frame=float(fr["face_w"]),
                sharpness_t=float(fr["sharpness"]),
                sharpness_p95=sharpness_p95,
                sigma_frame_range=sigma_range,
                velocity_frame=vel,
            )

            out_frames[fi] = paste_back(out_frames[fi], matched, mask_512 * a_scale, M_512s[idx_f])

        # Save representative Tri-Crop Loupe image (Original | Restored | Closest-Yaw Still) for the track's best frame
        if save_tri_crops and t_frames:
            best_local = max(range(len(t_frames)), key=lambda i: frame_likeness_list[i].likeness)
            fl = frame_likeness_list[best_local]
            o_img = (np.clip(orig_512s[best_local], 0, 1) * 255).astype(np.uint8)
            r_img = (np.clip(restored_512s[best_local], 0, 1) * 255).astype(np.uint8)
            still_match = next((f for f in pinfo["faces"] if f["filename"] == fl.closest_still_file), pinfo["faces"][0])
            s_img = cv2.cvtColor(cv2.imread(still_match["thumb_path"]), cv2.COLOR_BGR2RGB)
            s_img = cv2.resize(s_img, (512, 512), interpolation=cv2.INTER_CUBIC)
            tri = np.concatenate([o_img, r_img, s_img], axis=1)
            cv2.imwrite(
                str(tri_dir / f"track_{tr['track_id']:02d}_{pid}_f{t_frames[best_local]['frame']:04d}_L{fl.likeness}.jpg"),
                cv2.cvtColor(tri, cv2.COLOR_RGB2BGR),
                [int(cv2.IMWRITE_JPEG_QUALITY), 92],
            )

        lks = [fl.likeness for fl in frame_likeness_list]
        gains = [fl.delta_gain for fl in frame_likeness_list]
        per_track_reports.append(
            {
                "track_id": tr["track_id"],
                "person_id": pid,
                "display_name": pinfo["display_name"],
                "status": "rejected_track" if track_cancelled else "restored",
                "num_frames": len(t_frames),
                "accepted_frames": sum(1 for a in alphas if a > 0.001),
                "fail_rate": round(fail_rate, 3),
                "mean_likeness": round(float(np.mean(lks)), 1) if lks else 0.0,
                "p10_likeness": round(float(np.percentile(lks, 10)), 1) if lks else 0.0,
                "min_likeness": int(min(lks)) if lks else 0,
                "mean_delta_gain": round(float(np.mean(gains)), 4) if gains else 0.0,
                "mean_s_scan": round(float(np.mean([fl.s_scan for fl in frame_likeness_list])), 4) if frame_likeness_list else 0.0,
                "frames": [{"frame": fr["frame"], **fl.as_dict()} for fr, fl in zip(t_frames, frame_likeness_list)],
            }
        )

    # Encode restored preview MP4 (+ ProRes master if requested)
    out_bgr = [cv2.cvtColor((np.clip(f, 0, 1) * 255.0 + 0.5).astype(np.uint8), cv2.COLOR_RGB2BGR) for f in out_frames]
    true_fps = float(timeline["true_fps"])
    preview_mp4 = out_dir / "restored_preview.mp4"
    _write_video_ffmpeg(out_bgr, preview_mp4, true_fps, prores=False)

    elapsed = round(time.time() - t0, 2)
    report = {
        "engine": {
            "swapper": swapper_id,
            "enhancer": enhancer_id,
            "fidelity": fidelity,
            "gallery_blend": gallery_blend,
            "base_video": str(base_path),
            "relight_mode": relight_mode,
        },
        "timing": {
            "total_sec": elapsed,
            "video_frames": len(out_frames),
            "face_frames": total_face_frames,
            "s_per_video_frame": round(elapsed / max(1, len(out_frames)), 3),
            "s_per_face_frame": round(elapsed / max(1, total_face_frames), 3),
        },
        "summary": {
            "mean_likeness": round(float(np.mean(all_accepted_likeness)), 1) if all_accepted_likeness else 0.0,
            "p10_likeness": round(float(np.percentile(all_accepted_likeness, 10)), 1) if all_accepted_likeness else 0.0,
            "total_face_frames": total_face_frames,
            "accepted_frames": total_accepted,
            "rejected_frames": total_rejected,
            "rejected_tracks": rejected_tracks,
        },
        "preview_mp4": str(preview_mp4),
        "per_track": per_track_reports,
    }
    (out_dir / "likeness_report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return report
