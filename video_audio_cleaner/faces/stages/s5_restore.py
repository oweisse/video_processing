"""Stage 5: Face restoration, Likeness Safety Gate, and Photochemical/Remake Paste-Back.

Supports benchmarking and production rendering across swappers (`hyperswap_1b_256`, `inswapper_128`)
and enhancers (`codeformer`, `gfpgan_v14`), on top of either `clean.mov` (photochemical) or
any Stage 4b non-face reconstructed base video (`seedvr2_multiframe`, `flux3_keyframe_remake`).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import ctypes
import gc
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Optional

import cv2
import numpy as np

from ..adapters.crop_align import (
    blend_roi_patch,
    estimate_affine,
    paste_back,
    warp_face,
    warp_to_roi_patch,
    warp_with_matrix,
)
from ..adapters.embedders import ArcFaceEmbedder
from ..adapters.enhancers import FaceEnhancer, clean_lines, clean_lower_face, mouth_keep_weight
from ..adapters.masks import FaceMasker
from ..adapters.swappers import FaceSwapper
from ..color import apply_mtf_and_motion_psf, match_lab_clamped, relight_from_remake
from ..likeness import score_frame


class Stage5Cancelled(Exception):
    """Raised when cancel_check triggers during face restoration."""


def _release_memory() -> None:
    """Aggressively release Python, PyTorch MPS/CUDA, and macOS malloc pages back to the OS."""
    gc.collect()
    try:
        import torch
        if torch.cuda.is_available():
            torch.cuda.synchronize()
            torch.cuda.empty_cache()
        elif hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
            torch.mps.synchronize()
            torch.mps.empty_cache()
    except Exception:
        pass
    if sys.platform == "darwin":
        try:
            ctypes.CDLL("libSystem.B.dylib").malloc_zone_pressure_relief(None, 0)
        except Exception:
            pass


class _ExactFrameReader:
    """Frame-exact O(1)-RAM sequential video reader (avoids H.264 keyframe seek drift)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.cap: Optional[cv2.VideoCapture] = None
        self.cur_idx: int = 0
        self._open()

    def _open(self) -> None:
        if self.cap is not None:
            self.cap.release()
        self.cap = cv2.VideoCapture(str(self.path))
        if not self.cap.isOpened():
            raise RuntimeError(f"Could not open video: {self.path}")
        self.cur_idx = 0

    def read_indices(self, target_indices: list[int]) -> dict[int, np.ndarray]:
        """Decode exact RGB frames for sorted `target_indices` without storing unrequested frames."""
        if not target_indices:
            return {}
        ordered = sorted(set(int(i) for i in target_indices))
        if ordered[0] < self.cur_idx:
            self._open()
        assert self.cap is not None
        out: dict[int, np.ndarray] = {}
        for target in ordered:
            while self.cur_idx < target:
                if not self.cap.grab():
                    return out
                self.cur_idx += 1
            ok, bgr = self.cap.read()
            if not ok:
                break
            self.cur_idx += 1
            out[target] = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        return out

    def close(self) -> None:
        if self.cap is not None:
            self.cap.release()
            self.cap = None


def _probe_video_dims_and_count(path: Path) -> tuple[int, int, int]:
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        raise RuntimeError(f"Could not open video: {path}")
    try:
        ok, bgr = cap.read()
        if not ok:
            raise RuntimeError(f"Empty video: {path}")
        h, w = bgr.shape[:2]
        n = 1
        while cap.grab():
            n += 1
        return w, h, n
    finally:
        cap.release()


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
    cancel_check: Optional[Callable[[], bool]] = None,
    chunk_frames: int = 120,
    save_tri_crops: bool = True,
) -> dict:
    """Restore matched face tracks onto base_video_path (or clean.mov) in bounded O(1) RAM.

    Never holds full-HD video frame arrays in RAM: reads only tiny face crops in bounded
    track chunks (~120 frames with 8-frame overlap for seamless temporal smoothing), stores
    tight uint8 ROI face patches on disk, releases all ML models, and stream-composites
    1 full-HD frame at a time directly into ffmpeg.
    """
    t0 = time.time()
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    tri_dir = out_dir / "tri_crops"
    if save_tri_crops:
        tri_dir.mkdir(exist_ok=True)
    patches_dir = out_dir / "_patches"
    shutil.rmtree(patches_dir, ignore_errors=True)
    patches_dir.mkdir(exist_ok=True)

    clean_path = Path(timeline["clean_2x_path"])
    base_path = Path(base_video_path) if base_video_path else clean_path
    base_w, base_h, n_base_frames = _probe_video_dims_and_count(base_path)
    if input_from_base:
        w2, h2 = base_w, base_h
        n_video_frames = n_base_frames
    else:
        w2, h2, n_clean_frames = _probe_video_dims_and_count(clean_path)
        if n_base_frames != n_clean_frames:
            raise RuntimeError(f"Base video frame count ({n_base_frames}) != clean.mov ({n_clean_frames})")
        n_video_frames = n_clean_frames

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

    # Global P95 sharpness across all detected faces in the slice (absolute MTF reference)
    all_sharps = [fr["sharpness"] for tr in analysis["tracks"] for fr in tr["frames"] if fr["sharpness"] > 0]
    sharpness_p95 = float(np.percentile(all_sharps, 95)) if all_sharps else 120.0

    per_track_reports = []
    total_face_frames = 0
    total_accepted = 0
    total_rejected = 0
    rejected_tracks = 0
    all_accepted_likeness: list[int] = []
    # Map frame_idx -> list of (patch_npz_path, alpha_scale) to blend during final streaming encode
    frame_patches: dict[int, list[tuple[Path, float]]] = {}

    swapper = FaceSwapper(swapper_id)
    enhancer = FaceEnhancer(enhancer_id)
    masker = FaceMasker()
    verifier = ArcFaceEmbedder("glintr100", grayscale=True)

    M_512_to_112, _ = estimate_affine(
        np.array([[192.98138, 239.94708], [318.90277, 240.19360], [256.63416, 314.01935],
                  [201.26117, 371.41043], [313.08905, 371.15118]], dtype=np.float32),
        "arcface_112",
    )

    base_reader = _ExactFrameReader(base_path)
    clean_reader = None if input_from_base else _ExactFrameReader(clean_path)

    CHUNK_OVERLAP = 8  # > 7-frame mask smooth radius (3) and 3-tap DIS flow radius (1)
    chunk_sz = max(32, int(chunk_frames))

    try:
        for tr_idx, tr in enumerate(eligible_tracks):
            if cancel_check is not None and cancel_check():
                raise Stage5Cancelled("Cancelled during face restoration")
            pid = tr["person_id"]
            tid = int(tr["track_id"])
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

            t_frames = tr["frames"]
            n_tr = len(t_frames)
            ones_swap = np.ones((swapper.size, swapper.size), np.float32)
            erode_k15 = np.ones((15, 15), np.uint8)
            centers = [np.array(fr["kps"], dtype=np.float32).mean(axis=0) for fr in t_frames]

            # Track-level constant mouth weight (fixes per-frame lip strobing!)
            if mouth_preserve > 0.0:
                track_mw = max(0.0, 1.0 - float(mouth_preserve))
            else:
                track_mw = 1.0

            frame_likeness_list = [None] * n_tr
            track_patch_paths: dict[int, Path] = {}
            best_tri: Optional[tuple[int, int, np.ndarray, np.ndarray, object]] = None

            # Process this track in bounded chunks of `chunk_sz` frames (with overlap) so RAM stays O(1)!
            for c0 in range(0, n_tr, chunk_sz):
                if cancel_check is not None and cancel_check():
                    raise Stage5Cancelled("Cancelled during face restoration")
                c1 = min(n_tr, c0 + chunk_sz)
                lo = max(0, c0 - CHUNK_OVERLAP)
                hi = min(n_tr, c1 + CHUNK_OVERLAP)
                sub_frames = t_frames[lo:hi]
                needed_fis = [int(fr["frame"]) for fr in sub_frames]

                # Stream-read ONLY the frames needed for this chunk (then immediately warp & free them!)
                base_map = base_reader.read_indices(needed_fis)
                clean_map = base_map if input_from_base else clean_reader.read_indices(needed_fis)  # type: ignore[union-attr]

                def _prep_frame(fr: dict):
                    fi = int(fr["frame"])
                    kps = np.array(fr["kps"], dtype=np.float32)
                    src_u8 = clean_map[fi]
                    orig_u8, M_512 = warp_face(src_u8, kps, "ffhq_512")
                    orig_512 = orig_u8.astype(np.float32) / 255.0
                    if input_from_base:
                        base_512 = orig_512
                    else:
                        bf = base_map[fi]
                        if bf.shape[:2] != (h2, w2):
                            bf = cv2.resize(bf, (w2, h2), interpolation=cv2.INTER_LANCZOS4)
                        base_512 = warp_with_matrix(bf, M_512, 512).astype(np.float32) / 255.0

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
                    prepped = list(ex.map(_prep_frame, sub_frames))

                # Drop full-HD chunk frames IMMEDIATELY before running CodeFormer / masks!
                base_map.clear()
                if clean_map is not base_map:
                    clean_map.clear()
                del base_map, clean_map

                pre_512s = [p[0] for p in prepped]
                orig_512s = [p[1] for p in prepped]
                base_512s = [p[2] for p in prepped]
                M_512s = [p[3] for p in prepped]
                ears = [p[4] for p in prepped]
                mouth_ws = [p[5] for p in prepped]
                del prepped

                chunk_mw = track_mw
                if not input_from_base and mouth_ws:
                    chunk_mw = min(chunk_mw, float(np.median(mouth_ws)))

                def _build_mask_one(o512: np.ndarray) -> np.ndarray:
                    m512, _ = masker.build_blend_mask(
                        o512, erode_px=erode_px, feather_px=feather_px, mouth_keep_weight=chunk_mw
                    )
                    return m512

                # Overlap CPU BiSeNet+XSeg masks (4 threads) WITH MPS GPU batched fp16 CodeFormer!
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

                # Optical-flow-aligned, blink-gated 3-tap temporal filter in aligned 512 space
                restored_512s = _temporal_flow_3tap(restored_512s, ears, weight=temporal_weight)

                # Smooth masks across the chunk (overlap guarantees seamless boundaries)
                smooth_masks = _smooth_masks_temporal(raw_masks_all, window=7)
                del raw_masks_all

                # Verify ONLY owned frames [c0, c1) in this chunk
                own_start = c0 - lo
                own_end = c1 - lo

                def _verify_one(local_i: int):
                    fr = sub_frames[local_i]
                    r112 = cv2.warpAffine(restored_512s[local_i], M_512_to_112, (112, 112), flags=cv2.INTER_AREA)
                    o112 = cv2.warpAffine(orig_512s[local_i], M_512_to_112, (112, 112), flags=cv2.INTER_AREA)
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
                    chunk_fls = list(ver_ex.map(_verify_one, range(own_start, own_end)))

                # Save tight uint8 ROI patches for owned frames in this chunk
                for k_own, local_i in enumerate(range(own_start, own_end)):
                    global_i = c0 + k_own
                    fr = t_frames[global_i]
                    fl = chunk_fls[k_own]
                    frame_likeness_list[global_i] = fl

                    if save_tri_crops and (best_tri is None or fl.likeness > best_tri[0]):
                        o_img = (np.clip(orig_512s[local_i], 0, 1) * 255).astype(np.uint8)
                        r_img = (np.clip(restored_512s[local_i], 0, 1) * 255).astype(np.uint8)
                        best_tri = (fl.likeness, int(fr["frame"]), o_img, r_img, fl)

                    mask_512 = smooth_masks[local_i]
                    colored = match_lab_clamped(
                        restored_512s[local_i],
                        base_512s[local_i],
                        mask_512,
                        std_clamp=(0.7, 1.4),
                        luma_lock_sigma=48.0 if not relight_mode else 0.0,
                    )
                    if relight_mode:
                        colored = relight_from_remake(colored, base_512s[local_i], mask_512, light_scale=0.16, clarity=relight_clarity)

                    if sharp_base:
                        matched = colored
                    else:
                        vel = (0.0, 0.0)
                        if 0 < global_i < n_tr - 1:
                            dxy = 0.5 * (centers[global_i + 1] - centers[global_i - 1])
                            vel = (float(dxy[0]), float(dxy[1]))
                        matched = apply_mtf_and_motion_psf(
                            colored,
                            face_w_frame=float(fr["face_w"]),
                            sharpness_t=float(fr["sharpness"]),
                            sharpness_p95=sharpness_p95,
                            sigma_frame_range=(0.35, 1.80),
                            velocity_frame=vel,
                        )

                    roi = warp_to_roi_patch(matched, mask_512, M_512s[local_i], w2, h2)
                    if roi is not None:
                        x0, y0, rgb_u8, alpha_u8 = roi
                        p_path = patches_dir / f"t{tid:03d}_i{global_i:05d}.npz"
                        np.savez(p_path, xy=np.array([x0, y0], dtype=np.int32), rgb=rgb_u8, alpha=alpha_u8)
                        track_patch_paths[global_i] = p_path

                    done_face_frames += 1
                    if progress_cb is not None and (global_i == n_tr - 1 or done_face_frames % 12 == 0):
                        progress_cb(
                            done_face_frames,
                            max(1, planned_face_frames),
                            f"Restored {pinfo['display_name']} ({done_face_frames}/{planned_face_frames} faces)",
                        )

                del orig_512s, base_512s, M_512s, restored_512s, smooth_masks, chunk_fls
                _release_memory()

            # Track-level acceptance gating & temporal bridging across the full track
            accepted_flags = [fl.accepted for fl in frame_likeness_list]  # type: ignore[union-attr]
            fail_rate = sum(1 for a in accepted_flags if not a) / max(1, n_tr)
            track_cancelled = fail_rate > restore_max_fail
            alphas = [0.0] * n_tr if track_cancelled else _bridge_and_ramp_acceptance(accepted_flags, ramp_frames=4)
            if track_cancelled:
                rejected_tracks += 1

            for idx_f, fr in enumerate(t_frames):
                fi = int(fr["frame"])
                total_face_frames += 1
                a_scale = alphas[idx_f]
                p_path = track_patch_paths.get(idx_f)
                if a_scale <= 0.001 or p_path is None:
                    total_rejected += 1
                    if p_path is not None:
                        p_path.unlink(missing_ok=True)
                    continue
                total_accepted += 1
                all_accepted_likeness.append(frame_likeness_list[idx_f].likeness)  # type: ignore[union-attr]
                frame_patches.setdefault(fi, []).append((p_path, float(a_scale)))

            if save_tri_crops and best_tri is not None:
                _, best_fi, o_img, r_img, fl_best = best_tri
                still_match = next((f for f in pinfo["faces"] if f["filename"] == fl_best.closest_still_file), pinfo["faces"][0])
                s_img = cv2.cvtColor(cv2.imread(still_match["thumb_path"]), cv2.COLOR_BGR2RGB)
                s_img = cv2.resize(s_img, (512, 512), interpolation=cv2.INTER_CUBIC)
                tri = np.concatenate([o_img, r_img, s_img], axis=1)
                cv2.imwrite(
                    str(tri_dir / f"track_{tid:02d}_{pid}_f{best_fi:04d}_L{fl_best.likeness}.jpg"),
                    cv2.cvtColor(tri, cv2.COLOR_RGB2BGR),
                    [int(cv2.IMWRITE_JPEG_QUALITY), 92],
                )
            best_tri = None

            lks = [fl.likeness for fl in frame_likeness_list]  # type: ignore[union-attr]
            gains = [fl.delta_gain for fl in frame_likeness_list]  # type: ignore[union-attr]
            per_track_reports.append(
                {
                    "track_id": tid,
                    "person_id": pid,
                    "display_name": pinfo["display_name"],
                    "status": "rejected_track" if track_cancelled else "restored",
                    "num_frames": n_tr,
                    "accepted_frames": sum(1 for a in alphas if a > 0.001),
                    "fail_rate": round(fail_rate, 3),
                    "mean_likeness": round(float(np.mean(lks)), 1) if lks else 0.0,
                    "p10_likeness": round(float(np.percentile(lks, 10)), 1) if lks else 0.0,
                    "min_likeness": int(min(lks)) if lks else 0,
                    "mean_delta_gain": round(float(np.mean(gains)), 4) if gains else 0.0,
                    "mean_s_scan": round(float(np.mean([fl.s_scan for fl in frame_likeness_list])), 4) if frame_likeness_list else 0.0,  # type: ignore[union-attr]
                    "frames": [{"frame": fr["frame"], **fl.as_dict()} for fr, fl in zip(t_frames, frame_likeness_list)],  # type: ignore[union-attr]
                }
            )

        base_reader.close()
        if clean_reader is not None:
            clean_reader.close()

        # Release ALL ML models (HyperSwap, CodeFormer, BiSeNet/XSeg, GlintR100) BEFORE streaming encode!
        del swapper, enhancer, masker, verifier
        _release_memory()

        # Final O(1)-RAM streaming composite + libx264 encode (1 full-HD frame in RAM at a time!)
        true_fps = float(timeline["true_fps"])
        preview_mp4 = out_dir / "restored_preview.mp4"
        cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w2}x{h2}", "-r", f"{true_fps:.6f}",
            "-i", "-",
            "-c:v", "libx264", "-preset", "fast", "-crf", "14",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            str(preview_mp4),
        ]
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        assert proc.stdin is not None
        enc_cap = cv2.VideoCapture(str(base_path))
        if not enc_cap.isOpened():
            raise RuntimeError(f"Could not reopen base video for encoding: {base_path}")
        frames_written = 0
        try:
            fi = 0
            while True:
                if cancel_check is not None and fi % 25 == 0 and cancel_check():
                    raise Stage5Cancelled("Cancelled during final video encoding")
                ok, bgr = enc_cap.read()
                if not ok:
                    break
                rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
                if rgb.shape[:2] != (h2, w2):
                    rgb = cv2.resize(rgb, (w2, h2), interpolation=cv2.INTER_LANCZOS4)
                for p_path, a_scale in frame_patches.get(fi, ()):
                    with np.load(p_path) as pz:
                        xy = pz["xy"]
                        blend_roi_patch(rgb, int(xy[0]), int(xy[1]), pz["rgb"], pz["alpha"], alpha_scale=a_scale)
                proc.stdin.write(rgb.tobytes())
                frames_written += 1
                fi += 1
                if progress_cb is not None and (fi % 50 == 0 or fi == n_video_frames):
                    progress_cb(
                        max(1, planned_face_frames),
                        max(1, planned_face_frames),
                        f"Encoding final video ({fi}/{n_video_frames} frames)",
                    )
            proc.stdin.close()
            err = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
            rc = proc.wait()
        except Exception:
            try:
                proc.kill()
                proc.wait()
            except Exception:
                pass
            raise
        finally:
            enc_cap.release()
        if rc != 0:
            raise RuntimeError(f"ffmpeg encode failed ({rc}) for {preview_mp4}: {err[-300:]}")
    finally:
        base_reader.close()
        if clean_reader is not None:
            clean_reader.close()
        shutil.rmtree(patches_dir, ignore_errors=True)
        _release_memory()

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
            "video_frames": frames_written,
            "face_frames": total_face_frames,
            "s_per_video_frame": round(elapsed / max(1, frames_written), 3),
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
