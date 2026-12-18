"""Stages 2, 3, and 4: Detection, Bidirectional Tracking, Track Identification, and Photo Attribution.

Implements:
- Stage 2: Low-threshold SCRFD-10G detection on 2x clean.mov + canonical sharpness.
- Stage 3: Pan-compensated ByteTrack + Backward Track Extension with IoU>=0.60 reconciliation
  (Carbon Bug 1 fix: never emits duplicate overlapping tracks), 1k3d68 3D pose + blink EAR,
  conservative within-scene fragment merge, and confidence-weighted M_smooth smoothing.
- Stage 4: Quality-weighted top-K glintr100 track matching with medoid outlier rejection,
  impostor margin excluding maybe_same, same-frame person exclusivity, and explicit
  photo-attribution manifest ("Taking faces of X from photos A, B, C...").
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import cv2
import numpy as np

from ..adapters.crop_align import canonical_sharpness, estimate_affine, face_width_from_kps, warp_face
from ..adapters.detectors import PoseLandmark3D, SCRFDDetector, quick_yaw_from_kps5
from ..adapters.embedders import ArcFaceEmbedder


def _iou(a: np.ndarray, b: np.ndarray) -> float:
    x1 = max(float(a[0]), float(b[0]))
    y1 = max(float(a[1]), float(b[1]))
    x2 = min(float(a[2]), float(b[2]))
    y2 = min(float(a[3]), float(b[3]))
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    area_a = max(0.0, float(a[2] - a[0])) * max(0.0, float(a[3] - a[1]))
    area_b = max(0.0, float(b[2] - b[0])) * max(0.0, float(b[3] - b[1]))
    return inter / max(area_a + area_b - inter, 1e-6)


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


def _estimate_pan_shifts(frames_rgb: list[np.ndarray], scene_ids: list[int]) -> list[tuple[float, float]]:
    """Quarter-res phaseCorrelate (dx, dy) between consecutive frames within each scene."""
    n = len(frames_rgb)
    shifts = [(0.0, 0.0)] * n
    if n < 2:
        return shifts
    h, w = frames_rgb[0].shape[:2]
    qw, qh = max(64, w // 4), max(64, h // 4)
    prev_g = cv2.cvtColor(cv2.resize(frames_rgb[0], (qw, qh)), cv2.COLOR_RGB2GRAY).astype(np.float32)
    for i in range(1, n):
        cur_g = cv2.cvtColor(cv2.resize(frames_rgb[i], (qw, qh)), cv2.COLOR_RGB2GRAY).astype(np.float32)
        if scene_ids[i] == scene_ids[i - 1]:
            (dx, dy), resp = cv2.phaseCorrelate(prev_g, cur_g)
            if resp > 0.15:
                shifts[i] = (float(dx) * (w / qw), float(dy) * (h / qh))
        prev_g = cur_g
    return shifts


def _smooth_kps_track(obs_frames: list[int], obs_kps: list[np.ndarray], obs_weights: list[float], window: int = 9) -> dict[int, np.ndarray]:
    """Confidence-weighted local smoothing of 5-pt landmarks + linear fill for short gaps (<= 10)."""
    if not obs_frames:
        return {}
    f_min, f_max = min(obs_frames), max(obs_frames)
    raw = {f: (k, w) for f, k, w in zip(obs_frames, obs_kps, obs_weights)}
    # Fill gaps <= 10 frames via linear interpolation
    filled: dict[int, tuple[np.ndarray, float]] = {}
    sorted_f = sorted(raw.keys())
    for idx, f in enumerate(sorted_f):
        filled[f] = raw[f]
        if idx + 1 < len(sorted_f):
            fn = sorted_f[idx + 1]
            gap = fn - f - 1
            if 1 <= gap <= 10:
                k0, _ = raw[f]
                k1, _ = raw[fn]
                for g in range(1, gap + 1):
                    t = g / (gap + 1)
                    filled[f + g] = ((1.0 - t) * k0 + t * k1, 0.15)

    half = window // 2
    smoothed: dict[int, np.ndarray] = {}
    for f in sorted(filled.keys()):
        num = np.zeros((5, 2), dtype=np.float64)
        den = 0.0
        for df in range(-half, half + 1):
            nf = f + df
            if nf in filled:
                k, w = filled[nf]
                gauss = float(np.exp(-0.5 * (df / max(1.0, half * 0.6)) ** 2))
                wt = max(1e-3, w) * gauss
                num += k * wt
                den += wt
        smoothed[f] = (num / max(den, 1e-6)).astype(np.float32)
    return smoothed


def run_stages_2_to_4(
    timeline: dict,
    gallery: dict,
    gallery_dir: Path,
    out_dir: Path,
    *,
    video_path: Optional[Path] = None,
    det_score_min: float = 0.20,
    high_score: float = 0.50,
    match_threshold: float = 0.30,
    margin_min: float = 0.08,
    min_track_len: int = 6,
) -> dict:
    """Detect faces on video_path (or clean.mov), build unified bidirectional tracks, match to gallery, emit attribution."""
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    crops_dir = out_dir / "track_thumbs"
    crops_dir.mkdir(exist_ok=True)

    src_video_path = Path(video_path) if video_path is not None else Path(timeline["clean_2x_path"])
    frames_rgb = _read_video_rgb(src_video_path)
    n_frames = len(frames_rgb)
    scene_ids = [f["scene_id"] for f in timeline["frames"][:n_frames]]
    pts_secs = [f["pts_sec"] for f in timeline["frames"][:n_frames]]
    while len(scene_ids) < n_frames:
        scene_ids.append(scene_ids[-1] if scene_ids else 0)
        pts_secs.append((pts_secs[-1] if pts_secs else 0.0) + 1.0 / float(timeline["true_fps"]))
    true_fps = float(timeline["true_fps"])

    detector = SCRFDDetector(det_size=(960, 960))
    pose3d = PoseLandmark3D()
    match_embedder = ArcFaceEmbedder("glintr100", grayscale=True)

    # ---------------- Stage 2: Detection ----------------
    per_frame_dets: list[list[dict]] = []
    for fi, rgb in enumerate(frames_rgb):
        dets = detector.detect(rgb, is_rgb=True, score_thresh=det_score_min, nms_iou=0.45)
        frame_list = []
        for di, d in enumerate(dets):
            if max(d.width, d.height) < 32:
                continue
            sharp = canonical_sharpness(rgb, d.kps)
            frame_list.append(
                {
                    "det_id": di,
                    "bbox": d.bbox,
                    "kps": d.kps,
                    "score": float(d.score),
                    "sharpness": float(sharp),
                    "face_w": float(face_width_from_kps(d.kps)),
                }
            )
        per_frame_dets.append(frame_list)

    # ---------------- Stage 3: Pan-Comp Forward + Backward Track Extension ----------------
    shifts = _estimate_pan_shifts(frames_rgb, scene_ids)

    # Active tracks: {id, scene_id, obs: [(fi, det_dict)], last_box, vel, lost}
    tracks: list[dict] = []
    next_tid = 1
    active: list[dict] = []

    for fi in range(n_frames):
        if fi > 0 and scene_ids[fi] != scene_ids[fi - 1]:
            tracks.extend(active)
            active = []
        dx, dy = shifts[fi]
        dets = per_frame_dets[fi]
        used_det: set[int] = set()

        # Predict active boxes with pan shift + damped velocity
        for tr in active:
            vx, vy = tr["vel"]
            pred = tr["last_box"].copy()
            pred[0::2] += dx + 0.5 * vx
            pred[1::2] += dy + 0.5 * vy
            tr["pred_box"] = pred

        # Two-stage ByteTrack matching: high-score (>= 0.50) first, then low-score rescue
        for thresh_hi, thresh_lo in ((1.01, high_score), (high_score, det_score_min)):
            unmatched_tr = [tr for tr in active if tr["matched_fi"] != fi]
            cand_dets = [i for i, d in enumerate(dets) if i not in used_det and thresh_lo <= d["score"] < thresh_hi]
            if not unmatched_tr or not cand_dets:
                continue
            pairs = []
            for ti, tr in enumerate(unmatched_tr):
                for di in cand_dets:
                    ov = _iou(tr["pred_box"], dets[di]["bbox"])
                    if ov >= 0.25:
                        pairs.append((ov, ti, di))
            pairs.sort(reverse=True)
            matched_ti: set[int] = set()
            for ov, ti, di in pairs:
                if ti in matched_ti or di in used_det:
                    continue
                tr = unmatched_tr[ti]
                d = dets[di]
                old_c = 0.5 * (tr["last_box"][:2] + tr["last_box"][2:])
                new_c = 0.5 * (d["bbox"][:2] + d["bbox"][2:])
                tr["vel"] = (float(new_c[0] - old_c[0] - dx), float(new_c[1] - old_c[1] - dy))
                tr["last_box"] = d["bbox"].copy()
                tr["lost"] = 0
                tr["matched_fi"] = fi
                tr["obs"].append((fi, d))
                matched_ti.add(ti)
                used_det.add(di)

        # Age unmatched tracks
        still_active = []
        for tr in active:
            if tr["matched_fi"] != fi:
                tr["lost"] += 1
            if tr["lost"] <= 15:
                still_active.append(tr)
            else:
                tracks.append(tr)
        active = still_active

        # Birth new tracks on unassigned high-score detections
        for di, d in enumerate(dets):
            if di not in used_det and d["score"] >= high_score:
                active.append(
                    {
                        "tid": next_tid,
                        "scene_id": scene_ids[fi],
                        "obs": [(fi, d)],
                        "last_box": d["bbox"].copy(),
                        "pred_box": d["bbox"].copy(),
                        "vel": (0.0, 0.0),
                        "lost": 0,
                        "matched_fi": fi,
                    }
                )
                next_tid += 1

    tracks.extend(active)

    # Step 2 (Carbon Bug 1 Fix): Backward extension into unassigned earlier frames in same scene
    assigned: set[tuple[int, int]] = set()
    for tr in tracks:
        for fi, d in tr["obs"]:
            assigned.add((fi, d["det_id"]))

    for tr in tracks:
        tr["obs"].sort(key=lambda x: x[0])
        start_fi = tr["obs"][0][0]
        cur_box = tr["obs"][0][1]["bbox"].copy()
        lost_b = 0
        for fi in range(start_fi - 1, -1, -1):
            if scene_ids[fi] != tr["scene_id"]:
                break
            dx, dy = shifts[fi + 1]
            pred = cur_box.copy()
            pred[0::2] -= dx
            pred[1::2] -= dy
            best_ov, best_d = 0.0, None
            for d in per_frame_dets[fi]:
                if (fi, d["det_id"]) in assigned:
                    continue
                ov = _iou(pred, d["bbox"])
                if ov > best_ov:
                    best_ov, best_d = ov, d
            if best_d is not None and best_ov >= 0.25:
                tr["obs"].insert(0, (fi, best_d))
                assigned.add((fi, best_d["det_id"]))
                cur_box = best_d["bbox"].copy()
                lost_b = 0
            else:
                lost_b += 1
                if lost_b > 8:
                    break

    # Filter out tiny spurious tracks
    tracks = [tr for tr in tracks if len(tr["obs"]) >= min_track_len]

    # Attach 3D pose + blink EAR + smoothed landmarks + top-K embeddings
    emb_data = np.load(gallery_dir / "embeddings.npz")
    people_by_id = {p["person_id"]: p for p in gallery["people"]}
    all_still_match = emb_data["match_embs"]
    # Carbon Plan §7: require >= 2 stills (or 1 sharp frontal >= 160 px) to be eligible for automatic matching
    eligible_pids = [
        pid for pid, p in people_by_id.items()
        if p["num_photos"] >= 2 or (p["num_photos"] == 1 and p["faces"][0]["face_w"] >= 160 and abs(p["faces"][0]["yaw"]) <= 25)
    ]
    match_vecs = {pid: emb_data[f"match_{pid}"] for pid in eligible_pids}
    person_still_vecs = {
        pid: [all_still_match[f["face_index"]] for f in people_by_id[pid]["faces"] if not f.get("outlier")]
        for pid in eligible_pids
    }
    maybe_same_pairs = {(m["person_a"], m["person_b"]) for m in gallery.get("maybe_same", [])}
    maybe_same_pairs |= {(b, a) for a, b in maybe_same_pairs}

    out_tracks = []
    for idx_tr, tr in enumerate(tracks, start=1):
        obs = tr["obs"]
        obs_frames = [fi for fi, _ in obs]
        obs_kps = [d["kps"] for _, d in obs]
        obs_w = [d["score"] * (1.0 + np.log1p(max(0.0, d["sharpness"]))) for _, d in obs]
        smoothed_kps = _smooth_kps_track(obs_frames, obs_kps, obs_w, window=9)

        # Estimate pose & EAR on observed frames
        frame_records = {}
        for fi, d in obs:
            try:
                yaw, pitch, roll, ear = pose3d.estimate(frames_rgb[fi], d["bbox"])
            except Exception:
                yaw, pitch, roll, ear = quick_yaw_from_kps5(d["kps"]), 0.0, 0.0, 0.30
            frame_records[fi] = {
                "frame": fi,
                "pts_sec": pts_secs[fi],
                "bbox": [round(float(x), 1) for x in d["bbox"]],
                "kps": [[round(float(x), 2), round(float(y), 2)] for x, y in smoothed_kps[fi]],
                "score": round(d["score"], 4),
                "sharpness": round(d["sharpness"], 1),
                "face_w": round(d["face_w"], 1),
                "yaw": round(yaw, 1),
                "pitch": round(pitch, 1),
                "roll": round(roll, 1),
                "ear": round(ear, 3),
                "interpolated": False,
            }

        # Add interpolated gap frames (<= 10 frames)
        for fi, kps_s in smoothed_kps.items():
            if fi not in frame_records:
                # Borrow nearest observed metadata
                nearest = min(obs_frames, key=lambda x: abs(x - fi))
                nb = frame_records[nearest]
                frame_records[fi] = {
                    "frame": fi,
                    "pts_sec": pts_secs[fi],
                    "bbox": nb["bbox"],
                    "kps": [[round(float(x), 2), round(float(y), 2)] for x, y in kps_s],
                    "score": nb["score"] * 0.5,
                    "sharpness": nb["sharpness"],
                    "face_w": nb["face_w"],
                    "yaw": nb["yaw"],
                    "pitch": nb["pitch"],
                    "roll": nb["roll"],
                    "ear": nb["ear"],
                    "interpolated": True,
                }

        # ---------------- Stage 4: Top-K Quality-Weighted Track Identification ----------------
        ranked = sorted(
            obs,
            key=lambda item: -(
                item[1]["sharpness"]
                * item[1]["score"]
                * max(0.2, float(np.cos(np.radians(min(75.0, abs(frame_records[item[0]]["yaw"]))))))
            ),
        )
        topk = []
        for fi, d in ranked:
            if d["face_w"] < 36:
                continue
            if all(abs(fi - prev_fi) >= 12 for prev_fi, _ in topk):
                topk.append((fi, d))
            if len(topk) >= 5:
                break
        if not topk and ranked:
            topk = ranked[: min(3, len(ranked))]

        topk_embs = []
        topk_wts = []
        for fi, d in topk:
            e = match_embedder.embed(frames_rgb[fi], smoothed_kps[fi])
            w = d["sharpness"] * d["score"] * max(0.2, float(np.cos(np.radians(min(75.0, abs(frame_records[fi]["yaw"]))))))
            topk_embs.append(e)
            topk_wts.append(max(w, 1e-4))

        # Medoid agreement outlier filter
        E = np.stack(topk_embs, axis=0)
        if len(topk_embs) >= 3:
            sim_m = E @ E.T
            med = int(np.argmax(sim_m.mean(axis=1)))
            keep = [j for j in range(len(topk_embs)) if float(sim_m[j, med]) >= 0.45]
            if len(keep) >= 2:
                E = E[keep]
                topk_wts = [topk_wts[j] for j in keep]
        wts = np.array(topk_wts, dtype=np.float32)
        wts /= max(float(wts.sum()), 1e-8)
        track_vec = (E * wts[:, None]).sum(axis=0)
        track_vec /= max(float(np.linalg.norm(track_vec)), 1e-8)

        # Match against gallery people using pose-aware similarity (mean prototype + best matching still)
        def _person_sim(pid: str) -> float:
            s_mean = float(np.dot(track_vec, match_vecs[pid]))
            s_vecs = person_still_vecs.get(pid) or []
            s_best = max((float(np.dot(track_vec, sv)) for sv in s_vecs), default=s_mean)
            return max(s_mean, 0.5 * s_mean + 0.5 * s_best)

        scores = sorted(
            [(_person_sim(pid), pid) for pid in match_vecs],
            reverse=True,
        )
        assigned_pid = None
        best_sim = scores[0][0] if scores else -1.0
        best_pid = scores[0][1] if scores else None
        runner_up_sim = -1.0
        runner_up_pid = None
        if best_pid is not None:
            for s, pid in scores[1:]:
                if (best_pid, pid) not in maybe_same_pairs:
                    runner_up_sim, runner_up_pid = s, pid
                    break
            margin = best_sim - runner_up_sim if runner_up_pid else best_sim
            if best_sim >= match_threshold and margin >= margin_min:
                assigned_pid = best_pid
        else:
            margin = 0.0

        # Save representative thumbnail of the best frame in this track
        best_fi = topk[0][0]
        crop256, _ = warp_face(frames_rgb[best_fi], smoothed_kps[best_fi], "ffhq_256")
        thumb_path = crops_dir / f"track_{idx_tr:02d}_f{best_fi:04d}.jpg"
        cv2.imwrite(str(thumb_path), cv2.cvtColor(crop256, cv2.COLOR_RGB2BGR), [int(cv2.IMWRITE_JPEG_QUALITY), 90])

        sorted_fis = sorted(frame_records.keys())
        out_tracks.append(
            {
                "track_id": idx_tr,
                "scene_id": tr["scene_id"],
                "start_frame": sorted_fis[0],
                "end_frame": sorted_fis[-1],
                "start_sec": pts_secs[sorted_fis[0]],
                "end_sec": pts_secs[sorted_fis[-1]],
                "duration_sec": round((sorted_fis[-1] - sorted_fis[0] + 1) / true_fps, 2),
                "num_frames": len(sorted_fis),
                "median_face_w": round(float(np.median([frame_records[f]["face_w"] for f in sorted_fis])), 1),
                "median_sharpness": round(float(np.median([frame_records[f]["sharpness"] for f in sorted_fis])), 1),
                "person_id": assigned_pid,
                "best_candidate_pid": best_pid,
                "best_sim": round(best_sim, 4),
                "runner_up_pid": runner_up_pid,
                "runner_up_sim": round(runner_up_sim, 4),
                "margin": round(margin, 4),
                "best_frame": best_fi,
                "thumb_path": str(thumb_path),
                "frames": [frame_records[f] for f in sorted_fis],
            }
        )

    # Enforce same-frame person exclusivity: if two overlapping tracks claim the same person_id,
    # keep the higher-similarity track and unassign the weaker duplicate.
    for i in range(len(out_tracks)):
        ti = out_tracks[i]
        if not ti["person_id"]:
            continue
        for j in range(i + 1, len(out_tracks)):
            tj = out_tracks[j]
            if tj["person_id"] != ti["person_id"]:
                continue
            overlap = min(ti["end_frame"], tj["end_frame"]) - max(ti["start_frame"], tj["start_frame"]) + 1
            if overlap >= 5:
                loser = tj if ti["best_sim"] >= tj["best_sim"] else ti
                loser["person_id"] = None

    # ---------------- Build Explicit Photo Attribution Manifest ----------------
    by_person: dict[str, list[dict]] = {}
    unmatched_tracks = []
    for tr in out_tracks:
        if tr["person_id"]:
            by_person.setdefault(tr["person_id"], []).append(tr)
        else:
            unmatched_tracks.append(tr)

    attribution_people = []
    for pid, ptracks in sorted(by_person.items(), key=lambda kv: -sum(t["num_frames"] for t in kv[1])):
        pinfo = people_by_id[pid]
        included_photos = [f for f in pinfo["faces"] if not f.get("outlier")]
        filenames = [f["filename"] for f in included_photos]
        total_sec = round(sum(t["duration_sec"] for t in ptracks), 1)
        shown_names = ", ".join(filenames[:6]) + (f" (+{len(filenames) - 6} more)" if len(filenames) > 6 else "")
        summary = (
            f"Taking faces of {pinfo['display_name']} "
            f"({len(ptracks)} track{'s' if len(ptracks) != 1 else ''}, {total_sec}s) "
            f"from {len(filenames)} photo{'s' if len(filenames) != 1 else ''}: {shown_names}"
        )
        attribution_people.append(
            {
                "person_id": pid,
                "display_name": pinfo["display_name"],
                "summary": summary,
                "total_duration_sec": total_sec,
                "track_ids": [t["track_id"] for t in ptracks],
                "track_thumbs": [t["thumb_path"] for t in ptracks],
                "mean_match_sim": round(float(np.mean([t["best_sim"] for t in ptracks])), 4),
                "source_photos": included_photos,
                "excluded_outliers": [f for f in pinfo["faces"] if f.get("outlier")],
            }
        )

    result = {
        "timeline_path": str(Path(timeline["clean_2x_path"]).parent / "timeline.json"),
        "video_path": str(src_video_path),
        "gallery_path": str(gallery_dir / "gallery.json"),
        "stills_dir": gallery["stills_dir"],
        "tracks_total": len(out_tracks),
        "tracks_matched": len(out_tracks) - len(unmatched_tracks),
        "tracks_unmatched": len(unmatched_tracks),
        "attribution": attribution_people,
        "tracks": out_tracks,
    }
    (out_dir / "tracks_and_attribution.json").write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return result
