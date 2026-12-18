"""Stage 5: Face restoration, Likeness Safety Gate, and Photochemical/Remake Paste-Back.

Supports benchmarking and production rendering across swappers (`hyperswap_1b_256`, `inswapper_128`)
and enhancers (`codeformer`, `gfpgan_v14`), on top of either `clean.mov` (photochemical) or
any Stage 4b non-face reconstructed base video (`seedvr2_multiframe`, `flux3_keyframe_remake`).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import time
from pathlib import Path
from typing import Callable, Optional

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


def _temporal_flow_3tap(crops: list[np.ndarray], ears: list[float], *, weight: float = 0.24) -> list[np.ndarray]:
    """DIS optical-flow-aligned, FB-consistent & blink-gated 3-tap temporal filter in aligned 512 space.

    Computes DIS optical flow at 256x256 (upscaled 2x to 512x512) across 4 CPU threads — ~6x faster
    than single-threaded 512x512 flow while giving identical lip/expression alignment.
    """
    n = len(crops)
    if n < 3 or weight <= 1e-4:
        return crops
    h, w = crops[0].shape[:2]
    fh, fw = h // 2, w // 2
    grid_x, grid_y = np.meshgrid(np.arange(w, dtype=np.float32), np.arange(h, dtype=np.float32))
    grays = [
        cv2.resize(cv2.cvtColor((np.clip(c, 0, 1) * 255.0).astype(np.uint8), cv2.COLOR_RGB2GRAY), (fw, fh), interpolation=cv2.INTER_AREA)
        for c in crops
    ]

    def _up_flow(fl: np.ndarray) -> np.ndarray:
        up = cv2.resize(fl, (w, h), interpolation=cv2.INTER_LINEAR)
        up *= 2.0
        return up

    def _filter_one(i: int) -> np.ndarray:
        dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)
        c0, c1, c2 = crops[i - 1], crops[i], crops[i + 1]
        g0, g1, g2 = grays[i - 1], grays[i], grays[i + 1]
        fp = _up_flow(dis.calc(g1, g0, None))
        fn = _up_flow(dis.calc(g1, g2, None))
        bp = _up_flow(dis.calc(g0, g1, None))
        bn = _up_flow(dis.calc(g2, g1, None))

        mpx, mpy = grid_x + fp[..., 0], grid_y + fp[..., 1]
        mnx, mny = grid_x + fn[..., 0], grid_y + fn[..., 1]
        w0 = cv2.remap(c0, mpx, mpy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        w2 = cv2.remap(c2, mnx, mny, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)

        bp_w = cv2.remap(bp, mpx, mpy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        bn_w = cv2.remap(bn, mnx, mny, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        err_p = np.hypot(fp[..., 0] + bp_w[..., 0], fp[..., 1] + bp_w[..., 1])
        err_n = np.hypot(fn[..., 0] + bn_w[..., 0], fn[..., 1] + bn_w[..., 1])

        conf_p = np.clip(1.0 - (err_p - 1.5) / 2.5, 0.0, 1.0) * np.clip(1.0 - (np.abs(c1 - w0).mean(axis=2) - 0.06) / 0.12, 0.0, 1.0)
        conf_n = np.clip(1.0 - (err_n - 1.5) / 2.5, 0.0, 1.0) * np.clip(1.0 - (np.abs(c1 - w2).mean(axis=2) - 0.06) / 0.12, 0.0, 1.0)

        wp = (weight * conf_p).astype(np.float32)
        wn = (weight * conf_n).astype(np.float32)

        if abs(ears[i] - ears[i - 1]) > 0.04 or abs(ears[i] - ears[i + 1]) > 0.04:
            wp[185:290, 130:382] = 0.0
            wn[185:290, 130:382] = 0.0

        wc = 1.0 - wp - wn
        blended = wc[..., None] * c1 + wp[..., None] * w0 + wn[..., None] * w2
        return np.clip(blended, 0.0, 1.0).astype(np.float32)

    with ThreadPoolExecutor(max_workers=4) as ex:
        middle = list(ex.map(_filter_one, range(1, n - 1)))
    return [crops[0].copy(), *middle, crops[-1].copy()]


def _smooth_masks_temporal(masks: list[np.ndarray], window: int = 7) -> list[np.ndarray]:
    """7-frame Gaussian temporal smoothing of aligned 512x512 blend masks to stop edge breathing."""
    n = len(masks)
    if n < 3 or window <= 1:
        return masks
    half = window // 2
    sigma = max(1.0, half * 0.6)
    ks = np.array([np.exp(-0.5 * (d / sigma) ** 2) for d in range(-half, half + 1)], dtype=np.float32)
    out: list[np.ndarray] = []
    for i in range(n):
        acc = np.zeros_like(masks[0], dtype=np.float32)
        wsum = 0.0
        for idx_k, d in enumerate(range(-half, half + 1)):
            j = min(max(i + d, 0), n - 1)
            wt = float(ks[idx_k])
            acc += masks[j] * wt
            wsum += wt
        out.append(np.clip(acc / max(wsum, 1e-6), 0.0, 1.0))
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
    input_from_base: bool = False,
    mouth_preserve: float = 0.0,
    temporal_weight: float = 0.24,
    erode_px: int = 2,
    feather_px: int = 14,
    relight_clarity: float = 0.10,
    min_face_w: float = 48.0,
    max_median_yaw: float = 85.0,
    only_track_ids: Optional[set[int]] = None,
    only_person_ids: Optional[set[str]] = None,
    merge_people: Optional[dict[str, list[str]]] = None,
    excluded_filenames: Optional[dict[str, set[str]]] = None,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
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
    base_frames = _read_video_rgb(base_path)
    if input_from_base:
        # When operating directly on stabilized FlashVSR base, match base geometry verbatim
        clean_frames = base_frames
        h2, w2 = base_frames[0].shape[:2]
    else:
        clean_frames = _read_video_rgb(clean_path)
        if len(base_frames) != len(clean_frames):
            raise RuntimeError(f"Base video frame count ({len(base_frames)}) != clean.mov ({len(clean_frames)})")
        h2, w2 = clean_frames[0].shape[:2]

    out_frames = [
        (cv2.resize(f, (w2, h2), interpolation=cv2.INTER_LANCZOS4) if f.shape[:2] != (h2, w2) else f.copy())
        for f in base_frames
    ]

    emb_data = np.load(gallery_dir / "embeddings.npz")
    people_by_id = {p["person_id"]: p for p in gallery["people"]}
    match_vecs = {pid: emb_data[f"match_{pid}"] for pid in people_by_id}
    swap_vecs = {pid: emb_data[f"swap_{pid}"] for pid in people_by_id}
    all_still_match = emb_data["match_embs"]
    all_still_swap = emb_data["swap_embs"] if "swap_embs" in emb_data else None
    maybe_same_pairs = {(m["person_a"], m["person_b"]) for m in gallery.get("maybe_same", [])}
    maybe_same_pairs |= {(b, a) for a, b in maybe_same_pairs}

    # Pre-filter eligible tracks so progress_cb reports exact total face frames
    eligible_tracks = []
    for tr in analysis["tracks"]:
        if only_track_ids is not None and int(tr["track_id"]) not in only_track_ids:
            continue
        pid = tr.get("person_id")
        if not pid or pid not in people_by_id:
            continue
        if only_person_ids is not None and pid not in only_person_ids:
            continue
        med_w = float(tr.get("median_face_w", 0.0))
        med_abs_yaw = float(np.median([abs(float(f.get("yaw", 0.0))) for f in tr["frames"]])) if tr["frames"] else 0.0
        if only_person_ids is None and (med_w < min_face_w or med_abs_yaw > max_median_yaw):
            continue
        eligible_tracks.append(tr)
    planned_face_frames = sum(len(tr["frames"]) for tr in eligible_tracks)
    done_face_frames = 0
    if progress_cb is not None:
        progress_cb(0, max(1, planned_face_frames), f"Loading face models ({planned_face_frames} face frames)")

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

    for tr_idx, tr in enumerate(eligible_tracks):
        pid = tr["person_id"]
        pinfo = people_by_id[pid]
        merged_ids = [pid] + [x for x in (merge_people or {}).get(pid, []) if x in people_by_id and x != pid]
        excl = set((excluded_filenames or {}).get(pid, set()))

        def _proto_for(mid: str) -> tuple[np.ndarray, np.ndarray]:
            if not excl or all_still_swap is None:
                return swap_vecs[mid], match_vecs[mid]
            good_faces = [f for f in people_by_id[mid]["faces"] if not f.get("outlier") and f["filename"] not in excl]
            if not good_faces:
                return swap_vecs[mid], match_vecs[mid]
            idxs = [int(f["face_index"]) for f in good_faces]
            wts = np.array(
                [
                    max(0.1, float(np.cos(np.radians(min(75.0, abs(float(f.get("yaw", 0.0))))))))
                    * (1.0 + np.log1p(max(0.0, float(f.get("sharpness", 10.0)))))
                    for f in good_faces
                ],
                dtype=np.float32,
            )
            wts /= max(float(wts.sum()), 1e-8)
            sv = (all_still_swap[idxs] * wts[:, None]).sum(axis=0)
            mv = (all_still_match[idxs] * wts[:, None]).sum(axis=0)
            sv /= max(float(np.linalg.norm(sv)), 1e-8)
            mv /= max(float(np.linalg.norm(mv)), 1e-8)
            return sv.astype(np.float32), mv.astype(np.float32)

        s0, m0 = _proto_for(pid)
        if len(merged_ids) > 1:
            # Combine exact pose-matched cluster (0.6) with merged cluster(s) (0.4)
            s_vec = s0 * 0.6
            m_vec = m0 * 0.4
            w_other_s = 0.4 / (len(merged_ids) - 1)
            w_other_m = 0.6 / (len(merged_ids) - 1)
            for oid in merged_ids[1:]:
                so, mo = _proto_for(oid)
                s_vec = s_vec + so * w_other_s
                m_vec = m_vec + mo * w_other_m
            s_vec = s_vec / max(float(np.linalg.norm(s_vec)), 1e-8)
            m_vec = m_vec / max(float(np.linalg.norm(m_vec)), 1e-8)
        else:
            s_vec, m_vec = s0, m0
        source_latent = swapper.prepare_source_embedding(s_vec)
        person_stills = [
            (all_still_match[f["face_index"]], float(f["yaw"]), f["filename"])
            for mid in merged_ids
            for f in people_by_id[mid]["faces"]
            if not f.get("outlier") and f["filename"] not in excl
        ] or [
            (all_still_match[f["face_index"]], float(f["yaw"]), f["filename"])
            for mid in merged_ids
            for f in people_by_id[mid]["faces"]
            if not f.get("outlier")
        ]
        merged_set = set(merged_ids)
        other_vecs = [
            vec for qid, vec in match_vecs.items()
            if qid not in merged_set and not any((mid, qid) in maybe_same_pairs for mid in merged_set)
        ]

        # Phase A: Parallel 4-thread HyperSwap + uint8 crop prep, then overlapped MPS batched fp16 CodeFormer + CPU BiSeNet/XSeg masks!
        t_frames = tr["frames"]
        ones_swap = np.ones((swapper.size, swapper.size), np.float32)
        erode_k15 = np.ones((15, 15), np.uint8)

        def _prep_frame(fr: dict):
            fi = fr["frame"]
            kps = np.array(fr["kps"], dtype=np.float32)
            src_u8 = clean_frames[fi]
            orig_u8, M_512 = warp_face(src_u8, kps, "ffhq_512")
            orig_512 = orig_u8.astype(np.float32) / 255.0
            if input_from_base:
                base_512 = orig_512
            else:
                base_512 = warp_with_matrix(out_frames[fi], M_512, 512).astype(np.float32) / 255.0

            swapped_s, M_s = swapper.swap_in_frame(src_u8, kps, source_latent)
            M_s3 = np.vstack([M_s, [0, 0, 1]])
            M_512_3 = np.vstack([M_512, [0, 0, 1]])
            M_s_to_512 = (M_512_3 @ np.linalg.inv(M_s3))[:2].astype(np.float32)
            swapped_512 = cv2.warpAffine(swapped_s, M_s_to_512, (512, 512), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
            in_swap = cv2.warpAffine(ones_swap, M_s_to_512, (512, 512), flags=cv2.INTER_LINEAR)
            in_swap = cv2.GaussianBlur(cv2.erode(in_swap, erode_k15), (0, 0), 8)[..., None]
            pre_512 = np.clip(orig_512 * (1.0 - in_swap) + swapped_512 * in_swap, 0.0, 1.0)

            mw = 1.0 if input_from_base else mouth_keep_weight(orig_512)
            if not input_from_base:
                pre_512, _ = clean_lines(pre_512)
                pre_512 = clean_lower_face(pre_512)
            return pre_512, orig_512, base_512, M_512, float(fr.get("ear", 0.30)), mw

        with ThreadPoolExecutor(max_workers=4) as ex:
            prepped = list(ex.map(_prep_frame, t_frames))

        pre_512s = [p[0] for p in prepped]
        orig_512s = [p[1] for p in prepped]
        base_512s = [p[2] for p in prepped]
        M_512s = [p[3] for p in prepped]
        ears = [p[4] for p in prepped]
        mouth_ws = [p[5] for p in prepped]
        del prepped

        # Track-level constant mouth weight (fixes per-frame lip strobing!)
        track_mw = float(np.median(mouth_ws)) if mouth_ws else 1.0
        if mouth_preserve > 0.0:
            track_mw = min(track_mw, max(0.0, 1.0 - float(mouth_preserve)))
        elif input_from_base:
            track_mw = 1.0

        # Overlap CPU BiSeNet+XSeg masks (4 threads) WITH MPS GPU batched fp16 CodeFormer!
        def _build_mask_one(o512: np.ndarray) -> np.ndarray:
            m512, _ = masker.build_blend_mask(
                o512, erode_px=erode_px, feather_px=feather_px, mouth_keep_weight=track_mw
            )
            return m512

        with ThreadPoolExecutor(max_workers=4) as mask_ex:
            mask_futs = [mask_ex.submit(_build_mask_one, o) for o in orig_512s]
            enh_512s = enhancer.enhance_batch(pre_512s, fidelity=fidelity, batch_size=8)
            raw_masks_all = [f.result() for f in mask_futs]
        del pre_512s

        if gallery_blend < 0.999:
            restored_512s = [
                np.clip(e * gallery_blend + o * (1.0 - gallery_blend), 0.0, 1.0)
                for e, o in zip(enh_512s, orig_512s)
            ]
        else:
            restored_512s = enh_512s
        del enh_512s

        # 4) Optical-flow-aligned, blink-gated 3-tap temporal filter in aligned 512 space
        restored_512s = _temporal_flow_3tap(restored_512s, ears, weight=temporal_weight)

        # 5) Parallel Post-Enhancement Grayscale-Normalized Likeness Scoring & Safety Gate
        M_512_to_112, _ = estimate_affine(
            np.array([[192.98138, 239.94708], [318.90277, 240.19360], [256.63416, 314.01935],
                      [201.26117, 371.41043], [313.08905, 371.15118]], dtype=np.float32),
            "arcface_112",
        )

        def _verify_one(idx_f: int):
            fr = t_frames[idx_f]
            r112 = cv2.warpAffine(restored_512s[idx_f], M_512_to_112, (112, 112), flags=cv2.INTER_AREA)
            o112 = cv2.warpAffine(orig_512s[idx_f], M_512_to_112, (112, 112), flags=cv2.INTER_AREA)
            e_rest = verifier.embed_crop112(r112)
            e_orig = verifier.embed_crop112(o112)
            return score_frame(
                e_rest,
                e_orig,
                m_vec,
                person_stills,
                other_vecs,
                frame_yaw=float(fr["yaw"]),
                intra_sim_mean=pinfo.get("intra_sim_mean"),
                s_floor=restore_min_sim,
            )

        with ThreadPoolExecutor(max_workers=4) as ver_ex:
            frame_likeness_list = list(ver_ex.map(_verify_one, range(len(t_frames))))
        accepted_flags = [fl.accepted for fl in frame_likeness_list]

        fail_rate = sum(1 for a in accepted_flags if not a) / max(1, len(accepted_flags))
        track_cancelled = fail_rate > restore_max_fail
        alphas = [0.0] * len(t_frames) if track_cancelled else _bridge_and_ramp_acceptance(accepted_flags, ramp_frames=4)
        if track_cancelled:
            rejected_tracks += 1

        # Phase B: Photochemical / Remake-Integrated Paste-Back with 7-frame temporally smoothed masks
        raw_masks = [
            raw_masks_all[idx_f] if alphas[idx_f] > 0.001 else np.zeros((512, 512), dtype=np.float32)
            for idx_f in range(len(t_frames))
        ]
        smooth_masks = _smooth_masks_temporal(raw_masks, window=7)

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

            mask_512 = smooth_masks[idx_f]
            # Color match + low-freq L* lock (or remake broad lighting transfer)
            colored = match_lab_clamped(
                restored_512s[idx_f],
                base_512s[idx_f],
                mask_512,
                std_clamp=(0.7, 1.4),
                luma_lock_sigma=48.0 if not relight_mode else 0.0,
            )
            if relight_mode:
                colored = relight_from_remake(colored, base_512s[idx_f], mask_512, light_scale=0.16, clarity=relight_clarity)

            # Frame-space MTF + directional motion blur PSF ONLY on blurry VHS bases;
            # on crisp HD FlashVSR bases (`sharp_base=True`), preserve full restored sharpness
            # (otherwise fast zoom-out shots get smeared by a 15px motion PSF kernel).
            if sharp_base:
                matched = colored
            else:
                vel = (0.0, 0.0)
                if 0 < idx_f < len(t_frames) - 1:
                    dxy = 0.5 * (centers[idx_f + 1] - centers[idx_f - 1])
                    vel = (float(dxy[0]), float(dxy[1]))
                matched = apply_mtf_and_motion_psf(
                    colored,
                    face_w_frame=float(fr["face_w"]),
                    sharpness_t=float(fr["sharpness"]),
                    sharpness_p95=sharpness_p95,
                    sigma_frame_range=(0.35, 1.80),
                    velocity_frame=vel,
                )

            out_frames[fi] = paste_back(out_frames[fi], matched, mask_512 * a_scale, M_512s[idx_f])
            done_face_frames += 1
            if progress_cb is not None and (idx_f == len(t_frames) - 1 or (idx_f + 1) % 12 == 0):
                progress_cb(
                    done_face_frames,
                    max(1, planned_face_frames),
                    f"Restored {pinfo['display_name']} ({done_face_frames}/{planned_face_frames} faces)",
                )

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

    # Encode high-quality restored MP4 via libx264 (sandbox-safe & matched to FlashVSR bitrate)
    import subprocess
    true_fps = float(timeline["true_fps"])
    preview_mp4 = out_dir / "restored_preview.mp4"
    h_out, w_out = out_frames[0].shape[:2]
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w_out}x{h_out}", "-r", f"{true_fps:.6f}",
        "-i", "-",
        "-c:v", "libx264", "-preset", "fast", "-crf", "14",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        str(preview_mp4),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    for f in out_frames:
        proc.stdin.write(f.tobytes() if f.dtype == np.uint8 else (np.clip(f, 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8).tobytes())
    proc.stdin.close()
    err = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
    rc = proc.wait()
    if rc != 0:
        raise RuntimeError(f"ffmpeg encode failed ({rc}) for {preview_mp4}: {err[-300:]}")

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
