"""CLI & shared helpers for still-photo-anchored face restoration (after revamp OR combined with revamp).

Subcommands:
  analyze  Scan/cache the stills folder, track faces on a revamped HD video, match people to
           still photos, and emit an interactive attribution manifest ("Taking faces of X
           from photos A, B, C...") for user verification.
  apply    Apply verified face anchoring onto a revamped HD video, mux original audio, build
           side-by-side comparison, and register a new photo-anchored revamp version.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import cv2
import numpy as np

from video_audio_cleaner.faces.revamp_checkpoint import write_json_atomic
from video_audio_cleaner.faces.stages.s0_gallery import build_gallery
from video_audio_cleaner.faces.stages.s2_s3_s4_analyze import run_stages_2_to_4
from video_audio_cleaner.faces.stages.s5_restore import Stage5Cancelled, run_stage5_restore


def _emit(json_mode: bool, payload: dict) -> None:
    if json_mode:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        sys.stdout.flush()


def gallery_cache_dir(output_dir: Path, stills_dir: Path) -> Path:
    resolved = Path(stills_dir).expanduser().resolve()
    key = hashlib.sha1(str(resolved).encode("utf-8")).hexdigest()[:10]
    return Path(output_dir).expanduser().resolve() / "_faces_gallery" / key


def ensure_gallery(output_dir: Path, stills_dir: Path, *, force: bool = False, progress_cb=None) -> tuple[dict, Path]:
    gdir = gallery_cache_dir(output_dir, stills_dir)
    gal = build_gallery(stills_dir, gdir, force=force, progress_cb=progress_cb)
    return gal, gdir


def suggest_merges(gallery: dict, *, min_sim: float = 0.50) -> dict[str, list[dict]]:
    """Map each person_id to strong `maybe_same` cluster candidates (e.g. frontal vs profile splits)."""
    people_by_id = {p["person_id"]: p for p in gallery.get("people", [])}
    out: dict[str, list[dict]] = {}
    for pair in gallery.get("maybe_same", []):
        sim = float(pair.get("mean_sim", 0.0))
        if sim < min_sim:
            continue
        a, b = pair["person_a"], pair["person_b"]
        if a not in people_by_id or b not in people_by_id:
            continue
        for src, dst in ((a, b), (b, a)):
            p_dst = people_by_id[dst]
            sample_thumbs = [f["thumb_path"] for f in p_dst["faces"][:3] if f.get("thumb_path")]
            out.setdefault(src, []).append({
                "person_id": dst,
                "display_name": p_dst.get("display_name", dst),
                "num_photos": int(p_dst.get("num_photos", len(p_dst.get("faces", [])))),
                "mean_sim": round(sim, 4),
                "sample_thumbs": sample_thumbs,
            })
    for pid in out:
        out[pid].sort(key=lambda x: -x["mean_sim"])
    return out


def build_timeline_for_video(video_path: Path, *, start_sec: float = 0.0, fps_hint: float = 25.0) -> dict:
    """Build a lightweight timeline dict directly from a revamped MP4 (when s1/timeline.json isn't present)."""
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise RuntimeError(f"Could not open video: {video_path}")
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    fps = float(cap.get(cv2.CAP_PROP_FPS)) or fps_hint or 25.0
    scene_ids: list[int] = []
    cur_scene = 0
    prev_hist = None
    idx = 0
    while True:
        ok, bgr = cap.read()
        if not ok:
            break
        hsv = cv2.cvtColor(cv2.resize(bgr, (160, 120), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2HSV)
        hist = cv2.calcHist([hsv], [0, 1], None, [16, 16], [0, 180, 0, 256])
        cv2.normalize(hist, hist)
        if prev_hist is not None:
            corr = float(cv2.compareHist(prev_hist, hist, cv2.HISTCMP_CORREL))
            if corr < 0.45:
                cur_scene += 1
        scene_ids.append(cur_scene)
        prev_hist = hist
        idx += 1
    cap.release()
    if idx == 0:
        raise RuntimeError(f"No frames read from {video_path}")
    return {
        "source_path": str(video_path),
        "start_sec": start_sec,
        "duration_sec": idx / max(fps, 1.0),
        "clean_1x_size": [w // 2, h // 2],
        "clean_2x_size": [w, h],
        "true_fps": fps,
        "clean_2x_path": str(video_path),
        "frames": [
            {
                "clean_idx": i,
                "src_frame_offset": i,
                "pts_sec": round(start_sec + i / max(fps, 1.0), 4),
                "scene_id": scene_ids[i],
            }
            for i in range(idx)
        ],
    }


def load_or_build_timeline(revamp_dir: Path, video_path: Path, start_sec: float, fps_hint: float) -> dict:
    tl_path = revamp_dir / "s1" / "timeline.json"
    if tl_path.is_file():
        try:
            tl = json.loads(tl_path.read_text(encoding="utf-8"))
            if isinstance(tl, dict) and tl.get("frames"):
                return tl
        except (OSError, ValueError):
            pass
    return build_timeline_for_video(video_path, start_sec=start_sec, fps_hint=fps_hint)


def _load_revamp_manifest(output_dir: Path, revamp_id: str) -> tuple[dict, Path]:
    run_dir = Path(output_dir).expanduser().resolve() / "_video_revamp" / revamp_id
    mpath = run_dir / "manifest.json"
    if not mpath.is_file():
        raise FileNotFoundError(f"Revamp manifest not found: {mpath}")
    return json.loads(mpath.read_text(encoding="utf-8")), run_dir


def _build_orig_vs_anchored_side_by_side(
    orig_source: Path,
    anchored_video: Path,
    audio_source: Path,
    out_ba: Path,
    *,
    start_sec: float,
    duration_sec: float,
    fps: float,
    preset_label: str,
    base_before_after: Path | None = None,
    display_size: list[int] | tuple[int, int] | None = None,
    active_crop: list[int] | tuple[int, int, int, int] | None = None,
    crop_pillarbox: bool = True,
) -> None:
    """Build frame-locked Original | Photo-Anchored HD side-by-side MP4 with original audio.

    Preserves exact display aspect ratio and matches the active pillarbox crop used during
    Stage 1 cleaning (reusing the left half of ``base_before_after`` when available for
    exact 1:1 cadence alignment).
    """
    c_anch = cv2.VideoCapture(str(anchored_video))
    ok_a, f_a = c_anch.read()
    if not ok_a:
        c_anch.release()
        raise RuntimeError(f"Could not read anchored video: {anchored_video}")
    ah, aw = f_a.shape[:2]
    half_w = 960
    half_h = max(240, int(round(half_w * (ah / float(aw)) / 2.0)) * 2)
    if half_h > 960:
        half_h = 960
        half_w = max(320, int(round(half_h * (aw / float(ah)) / 2.0)) * 2)

    # Prefer the left half of the base revamp's before_after.mp4 when available: it already has
    # exact SAR normalization, exact active-picture pillarbox crop, and exact cadence alignment.
    c_base_ba = None
    base_ba_has_label = False
    if base_before_after is not None and base_before_after.is_file():
        cand = cv2.VideoCapture(str(base_before_after))
        ok_b, f_b = cand.read()
        if ok_b and f_b.shape[1] >= 640 and f_b.shape[0] >= 240:
            c_base_ba = cand
            first_base_frame = f_b
            base_ba_has_label = True
        else:
            cand.release()
            first_base_frame = None
    else:
        first_base_frame = None

    orig_proc = None
    orig_frame_bytes = half_w * half_h * 3
    if c_base_ba is None:
        # Build SAR-correct, active-crop-matched, aspect-ratio-safe filtergraph for raw original
        vf_parts = [f"fps={fps:.6f}"]
        if display_size and len(display_size) == 2 and active_crop and len(active_crop) == 4:
            dw, dh = int(display_size[0]), int(display_size[1])
            cx, cy, cw, ch = (int(v) for v in active_crop)
            vf_parts.append(f"scale={dw}:{dh}:flags=lanczos,setsar=1")
            if crop_pillarbox and cw > 0 and ch > 0:
                vf_parts.append(f"crop={cw}:{ch}:{cx}:{cy}")
        else:
            # Square-pixel normalization honoring container SAR; never distort aspect ratio
            vf_parts.append("scale=trunc(iw*sar/2)*2:ih:flags=lanczos,setsar=1")
        vf_parts.append(
            f"scale={half_w}:{half_h}:flags=lanczos:force_original_aspect_ratio=decrease,"
            f"pad={half_w}:{half_h}:(ow-iw)/2:(oh-ih)/2:black"
        )
        orig_cmd = [
            "ffmpeg", "-v", "error",
            "-ss", f"{start_sec:.6f}", "-t", f"{duration_sec + 0.5:.6f}",
            "-i", str(orig_source),
            "-vf", ",".join(vf_parts),
            "-f", "rawvideo", "-pix_fmt", "bgr24", "-",
        ]
        orig_proc = subprocess.Popen(orig_cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
        assert orig_proc.stdout is not None

    # Check whether audio_source has audio
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(audio_source)],
        capture_output=True, text=True, start_new_session=True,
    )
    has_audio = bool(probe.stdout.strip())

    tmp_ba = out_ba.with_name(out_ba.stem + ".tmp" + out_ba.suffix)
    enc_cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "rawvideo", "-pix_fmt", "bgr24",
        "-s", f"{half_w * 2}x{half_h}", "-r", f"{fps:.6f}",
        "-i", "-",
    ]
    if has_audio:
        enc_cmd += ["-i", str(audio_source), "-map", "0:v:0", "-map", "1:a:0", "-c:a", "copy", "-shortest"]
    else:
        enc_cmd += ["-map", "0:v:0", "-an"]
    enc_cmd += [
        "-c:v", "libx264", "-preset", "fast", "-crf", "17",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        str(tmp_ba),
    ]
    enc_proc = subprocess.Popen(enc_cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    assert enc_proc.stdin is not None

    idx = 0
    cur_a = f_a
    cur_b = first_base_frame
    last_left = None
    try:
        while True:
            if c_base_ba is not None:
                if cur_b is not None:
                    bh, bw = cur_b.shape[:2]
                    left_raw = cur_b[:, : bw // 2]
                    if left_raw.shape[1] != half_w or left_raw.shape[0] != half_h:
                        left = cv2.resize(left_raw, (half_w, half_h), interpolation=cv2.INTER_AREA)
                    else:
                        left = left_raw.copy()
                    last_left = left
                elif last_left is not None:
                    left = last_left.copy()
                else:
                    left = cv2.resize(cur_a, (half_w, half_h), interpolation=cv2.INTER_AREA)
            else:
                assert orig_proc is not None and orig_proc.stdout is not None
                buf = orig_proc.stdout.read(orig_frame_bytes)
                if len(buf) == orig_frame_bytes:
                    left = np.frombuffer(buf, dtype=np.uint8).reshape(half_h, half_w, 3).copy()
                    last_left = left
                elif last_left is not None:
                    left = last_left.copy()
                else:
                    left = cv2.resize(cur_a, (half_w, half_h), interpolation=cv2.INTER_AREA)

            right = cv2.resize(cur_a, (half_w, half_h), interpolation=cv2.INTER_AREA)
            t_cur = start_sec + idx / max(fps, 1.0)
            mm, ss = divmod(t_cur, 60.0)
            clock = f"{int(mm):d}:{ss:05.2f}"

            if not base_ba_has_label:
                cv2.rectangle(left, (12, 12), (290, 46), (0, 0, 0), -1)
                cv2.putText(left, f"ORIGINAL  {clock}", (20, 36), cv2.FONT_HERSHEY_SIMPLEX, 0.68, (240, 240, 240), 2, cv2.LINE_AA)
            right_lbl = f"PHOTO-ANCHORED ({preset_label})  {clock}"
            cv2.rectangle(right, (12, 12), (min(half_w - 12, 28 + 13 * len(right_lbl)), 46), (0, 0, 0), -1)
            cv2.putText(right, right_lbl, (20, 36), cv2.FONT_HERSHEY_SIMPLEX, 0.68, (130, 255, 155), 2, cv2.LINE_AA)
            cv2.line(left, (half_w - 1, 0), (half_w - 1, half_h), (40, 40, 40), 2)

            enc_proc.stdin.write(np.hstack([left, right]).tobytes())
            idx += 1
            ok_a, cur_a = c_anch.read()
            if not ok_a:
                break
            if c_base_ba is not None:
                ok_b, next_b = c_base_ba.read()
                cur_b = next_b if ok_b else None
        enc_proc.stdin.close()
        err = enc_proc.stderr.read().decode("utf-8", errors="replace") if enc_proc.stderr else ""
        rc = enc_proc.wait()
    finally:
        c_anch.release()
        if c_base_ba is not None:
            c_base_ba.release()
        if orig_proc is not None:
            try:
                if orig_proc.stdout is not None:
                    orig_proc.stdout.close()
                orig_proc.terminate()
                orig_proc.wait(timeout=2.0)
            except Exception:
                pass
    if rc != 0:
        tmp_ba.unlink(missing_ok=True)
        raise RuntimeError(f"Side-by-side encode failed (rc={rc}): {err[-300:]}")
    os.replace(tmp_ba, out_ba)


def format_attribution_summary(
    display_name: str,
    track_count: int,
    total_sec: float,
    filenames: list[str],
) -> str:
    shown = ", ".join(filenames[:5]) + (f" (+{len(filenames) - 5} more)" if len(filenames) > 5 else "")
    return (
        f"Taking faces of {display_name} "
        f"({track_count} track{'s' if track_count != 1 else ''}, {total_sec:.1f} s) "
        f"from {len(filenames)} photo{'s' if len(filenames) != 1 else ''}: {shown}"
    )


def run_analyze_command(args, json_mode: bool) -> int:
    output_dir = args.output_dir.expanduser().resolve()
    stills_dir = args.stills_dir.expanduser().resolve()
    if not stills_dir.is_dir():
        raise FileNotFoundError(f"Photos folder not found: {stills_dir}")

    base_manifest, base_dir = _load_revamp_manifest(output_dir, args.base_revamp_id)
    base_video = Path(base_manifest["restored_path"])
    if not base_video.is_file():
        raise FileNotFoundError(f"Revamped video not found: {base_video}")

    _emit(json_mode, {"event": "step", "index": 1, "total": 2, "title": "Indexing high-res reference photos"})
    t_gal0 = time.perf_counter()

    def on_gal_prog(done_i: int, tot_i: int, msg: str) -> None:
        elapsed = max(0.01, time.perf_counter() - t_gal0)
        eta = (elapsed / done_i) * max(0, tot_i - done_i) if done_i >= 2 else None
        _emit(json_mode, {
            "event": "progress",
            "prefix": msg,
            "processed_sec": float(done_i),
            "total_sec": float(max(1, tot_i)),
            "speed": f"{done_i}/{tot_i} photos",
            "eta_sec": round(eta, 1) if eta is not None else None,
        })

    gallery, gdir = ensure_gallery(output_dir, stills_dir, force=bool(args.rescan_gallery), progress_cb=on_gal_prog)
    _emit(json_mode, {
        "event": "message", "level": "info",
        "text": f"Gallery ready: {gallery['photos_scanned']} photos, {gallery['faces_detected']} faces, {gallery['people_count']} people",
    })

    _emit(json_mode, {"event": "step", "index": 2, "total": 2, "title": "Detecting & matching faces in revamped video"})
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    h = hashlib.sha1(f"{args.base_revamp_id}:{stills_dir}:{stamp}".encode()).hexdigest()[:6]
    analysis_id = f"ana_{stamp}_{h}"
    ana_dir = output_dir / "_faces_analyze" / analysis_id
    ana_dir.mkdir(parents=True, exist_ok=True)

    timeline = load_or_build_timeline(
        base_dir, base_video,
        start_sec=float(base_manifest.get("start_sec", 0.0)),
        fps_hint=float(base_manifest.get("fps", 25.0)),
    )
    t_ana0 = time.perf_counter()

    def on_ana_prog(done_i: int, tot_i: int, msg: str) -> None:
        elapsed = max(0.01, time.perf_counter() - t_ana0)
        frac = max(0.01, min(0.99, done_i / max(1, tot_i)))
        eta = (elapsed / frac) * max(0.0, 1.0 - frac) if done_i >= 15 else None
        _emit(json_mode, {
            "event": "progress",
            "prefix": msg,
            "processed_sec": round(float(done_i), 1),
            "total_sec": round(float(max(1, tot_i)), 1),
            "speed": msg,
            "eta_sec": round(eta, 1) if eta is not None else None,
        })

    res = run_stages_2_to_4(timeline, gallery, gdir, ana_dir, video_path=base_video, progress_cb=on_ana_prog)
    merges = suggest_merges(gallery, min_sim=0.50)

    # Enrich attribution cards for the interactive review UI
    tracks_by_pid: dict[str, list[dict]] = {}
    for tr in res["tracks"]:
        if tr.get("person_id"):
            tracks_by_pid.setdefault(tr["person_id"], []).append(tr)

    people_cards = []
    for a in res["attribution"]:
        pid = a["person_id"]
        ptracks = tracks_by_pid.get(pid, [])
        face_frames = sum(int(t["num_frames"]) for t in ptracks)
        max_w = max((float(t.get("median_face_w", 0.0)) for t in ptracks), default=0.0)
        min_yaw = min(
            (float(np.median([abs(float(f.get("yaw", 0.0))) for f in t["frames"]])) for t in ptracks if t.get("frames")),
            default=0.0,
        )
        default_enabled = max_w >= 48.0 and min_yaw <= 85.0
        suggested = merges.get(pid, [])
        default_merge_ids = [m["person_id"] for m in suggested if m["mean_sim"] >= 0.55]
        people_cards.append({
            "person_id": pid,
            "display_name": a["display_name"],
            "summary": a["summary"],
            "enabled_default": default_enabled,
            "disabled_reason": None if default_enabled else f"Small or extreme side profile ({max_w:.0f} px, {min_yaw:.0f}° yaw)",
            "track_ids": a["track_ids"],
            "track_thumbs": a["track_thumbs"],
            "total_duration_sec": a["total_duration_sec"],
            "face_frames": face_frames,
            "mean_match_sim": a["mean_match_sim"],
            "median_face_w": round(max_w, 1),
            "suggested_merges": suggested,
            "default_merge_ids": default_merge_ids,
            "source_photos": [
                {
                    "filename": f["filename"],
                    "thumb_path": f["thumb_path"],
                    "yaw": round(float(f.get("yaw", 0.0)), 1),
                    "sharpness": round(float(f.get("sharpness", 0.0)), 1),
                }
                for f in a["source_photos"][:40]
            ],
            "total_source_photos": len(a["source_photos"]),
        })

    default_face_frames = sum(c["face_frames"] for c in people_cards if c["enabled_default"])
    review = {
        "analysis_id": analysis_id,
        "base_revamp_id": args.base_revamp_id,
        "base_video": str(base_video),
        "stills_dir": str(stills_dir),
        "gallery_dir": str(gdir),
        "tracks_total": res["tracks_total"],
        "tracks_matched": res["tracks_matched"],
        "tracks_unmatched": res["tracks_unmatched"],
        "default_face_frames": default_face_frames,
        "est_seconds": int(round(max(5.0, default_face_frames * 0.27 + 12.0))),
        "s_per_face": 0.27,
        "people": people_cards,
    }
    review_path = ana_dir / "review.json"
    write_json_atomic(review_path, review)
    _emit(json_mode, {
        "event": "result",
        "output": str(review_path),
        "sidecar": str(review_path),
        "replaced": False,
        "results": review,
    })
    return 0


def run_apply_command(args, json_mode: bool) -> int:
    t_all = time.perf_counter()
    output_dir = args.output_dir.expanduser().resolve()
    base_manifest, base_dir = _load_revamp_manifest(output_dir, args.base_revamp_id)
    base_video = Path(base_manifest["restored_path"])
    if not base_video.is_file():
        raise FileNotFoundError(f"Base revamped video not found: {base_video}")

    ana_dir = output_dir / "_faces_analyze" / args.analysis_id
    review = json.loads((ana_dir / "review.json").read_text(encoding="utf-8"))
    analysis = json.loads((ana_dir / "tracks_and_attribution.json").read_text(encoding="utf-8"))
    gdir = Path(review["gallery_dir"])
    gallery_path = gdir / "gallery.json"
    gallery = json.loads(gallery_path.read_text(encoding="utf-8"))
    people_by_id = {p["person_id"]: p for p in gallery["people"]}

    decisions = json.loads(args.decisions_json) if args.decisions_json else {}
    people_dec = decisions.get("people") or []
    mouth_preserve = float(decisions.get("mouth_preserve", 0.42))
    custom_tag = (decisions.get("tag") or "").strip() or None

    # Persist any user-edited display names back to the cached gallery so future clips remember them!
    enabled_pids: set[str] = set()
    merge_people: dict[str, list[str]] = {}
    excluded_filenames: dict[str, set[str]] = {}
    merged_into_map: dict[str, str] = {}
    gallery_dirty = False
    if people_dec:
        dec_by_id = {pd.get("person_id"): pd for pd in people_dec if pd.get("person_id") in people_by_id}
        # First resolve any user-driven merges (`merged_into`) into symmetric cluster groups
        for pid, pd in dec_by_id.items():
            target = pd.get("merged_into")
            if target and target in people_by_id and target != pid:
                merged_into_map[pid] = target

        for pid, pd in dec_by_id.items():
            root = merged_into_map.get(pid, pid)
            root_pd = dec_by_id.get(root, pd)
            new_name = (root_pd.get("display_name") or "").strip()
            if new_name and new_name != people_by_id[pid].get("display_name"):
                people_by_id[pid]["display_name"] = new_name
                gallery_dirty = True
            if root_pd.get("enabled", True):
                enabled_pids.add(pid)
            mids = [m for m in (root_pd.get("merge_ids") or []) if m in people_by_id and m != pid]
            # Also include all members of the same user-merged group symmetrically
            group_members = [
                other for other in dec_by_id
                if other != pid and merged_into_map.get(other, other) == root
            ]
            combined_mids = list(dict.fromkeys(mids + group_members))
            if combined_mids:
                merge_people[pid] = combined_mids
            ex = {str(x) for x in (root_pd.get("excluded_filenames") or []) if x}
            if ex:
                excluded_filenames[pid] = ex
    else:
        for c in review.get("people", []):
            if c.get("enabled_default"):
                enabled_pids.add(c["person_id"])
                if c.get("default_merge_ids"):
                    merge_people[c["person_id"]] = list(c["default_merge_ids"])

    if not enabled_pids:
        raise ValueError("No people were selected for face anchoring.")

    if gallery_dirty:
        write_json_atomic(gallery_path, gallery)

    # Create a new sibling revamp folder so the base Revamped HD version is preserved for side-by-side Compare!
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    h = hashlib.sha1(f"{args.base_revamp_id}:{args.analysis_id}:{stamp}".encode()).hexdigest()[:6]
    run_id = f"revamp_{stamp}_{h}_faces"
    run_dir = output_dir / "_video_revamp" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    timeline = load_or_build_timeline(
        base_dir, base_video,
        start_sec=float(base_manifest.get("start_sec", 0.0)),
        fps_hint=float(base_manifest.get("fps", 25.0)),
    )
    total_sec = float(base_manifest.get("duration_sec", timeline["duration_sec"]))

    _emit(json_mode, {"event": "step", "index": 1, "total": 3, "title": "Anchoring faces from high-res photos"})
    t_face0 = time.perf_counter()

    def on_face_prog(done_f: int, total_f: int, msg: str) -> None:
        elapsed = max(0.01, time.perf_counter() - t_face0)
        frac = max(0.02, min(0.99, done_f / max(1, total_f)))
        eta = (elapsed / done_f) * max(0, total_f - done_f) if done_f >= 4 else max(2.0, total_f * 0.27)
        _emit(json_mode, {
            "event": "progress",
            "prefix": msg,
            "processed_sec": round(total_sec * frac, 2),
            "total_sec": round(total_sec, 2),
            "speed": f"{done_f}/{total_f} faces",
            "eta_sec": round(max(0.0, eta), 1),
        })

    cancel_event = threading.Event()
    def _on_sig(_signum, _frame):
        cancel_event.set()
    signal.signal(signal.SIGINT, _on_sig)
    signal.signal(signal.SIGTERM, _on_sig)

    try:
        rep = run_stage5_restore(
            timeline,
            analysis,
            gallery,
            gdir,
            run_dir,
            base_video_path=base_video,
            swapper_id="hyperswap_1b_256",
            enhancer_id="codeformer",
            fidelity=0.82,
            gallery_blend=0.85,
            restore_min_sim=0.33,
            restore_max_fail=0.45,
            relight_mode=True,
            relight_clarity=0.10,
            sharp_base=True,
            input_from_base=True,
            mouth_preserve=mouth_preserve,
            temporal_weight=0.25,
            erode_px=2,
            feather_px=14,
            only_person_ids=enabled_pids,
            merge_people=merge_people,
            excluded_filenames=excluded_filenames,
            progress_cb=on_face_prog,
            cancel_check=cancel_event.is_set,
        )
    except Stage5Cancelled:
        shutil.rmtree(run_dir, ignore_errors=True)
        _emit(json_mode, {"event": "message", "level": "info", "text": "Face anchoring cancelled cleanly."})
        return 130

    # Step 2: Mux original audio directly from base revamp's restored.mp4
    _emit(json_mode, {"event": "step", "index": 2, "total": 3, "title": "Muxing original audio"})
    raw_mp4 = Path(rep["preview_mp4"])
    restored_mp4 = run_dir / "restored.mp4"
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(base_video)],
        capture_output=True, text=True, start_new_session=True,
    )
    has_audio = bool(probe.stdout.strip())
    if has_audio:
        tmp_r = run_dir / "restored.tmp.mp4"
        subprocess.run([
            "ffmpeg", "-y", "-v", "error",
            "-i", str(raw_mp4), "-i", str(base_video),
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "copy", "-c:a", "copy", "-shortest", "-movflags", "+faststart",
            str(tmp_r),
        ], check=True, start_new_session=True)
        os.replace(tmp_r, restored_mp4)
        raw_mp4.unlink(missing_ok=True)
    else:
        os.replace(raw_mp4, restored_mp4)

    # Step 3: Build Original | Photo-Anchored side-by-side comparison MP4
    _emit(json_mode, {"event": "step", "index": 3, "total": 3, "title": "Building side-by-side preview"})
    before_after_mp4 = run_dir / "before_after.mp4"
    orig_source = Path(base_manifest["source_path"])
    base_ba_path = Path(base_manifest.get("before_after_path") or (base_run_dir / "before_after.mp4"))
    if orig_source.is_file() or base_ba_path.is_file():
        _build_orig_vs_anchored_side_by_side(
            orig_source,
            restored_mp4,
            base_video,
            before_after_mp4,
            start_sec=float(base_manifest["start_sec"]),
            duration_sec=total_sec,
            fps=float(base_manifest.get("fps", timeline["true_fps"])),
            preset_label=base_manifest.get("preset_label", "HD"),
            base_before_after=base_ba_path if base_ba_path.is_file() else None,
            display_size=timeline.get("display_size"),
            active_crop=timeline.get("active_crop"),
            crop_pillarbox=bool(base_manifest.get("crop_pillarbox", True)),
        )

    # Build final explicit attribution list ("Taking faces of X from photos A, B, C...")
    attribution_summaries = []
    by_pid_tracks: dict[str, list[dict]] = {}
    for tr in rep["per_track"]:
        root_pid = merged_into_map.get(tr["person_id"], tr["person_id"])
        by_pid_tracks.setdefault(root_pid, []).append(tr)
    fps = float(base_manifest.get("fps", timeline["true_fps"]))
    for pid, ptrs in by_pid_tracks.items():
        pinfo = people_by_id[pid]
        mids = [pid] + merge_people.get(pid, [])
        excl = excluded_filenames.get(pid, set())
        fnames = list(dict.fromkeys(
            f["filename"]
            for mid in mids
            for f in people_by_id[mid]["faces"]
            if not f.get("outlier") and f["filename"] not in excl
        ))
        tot_f = sum(int(t.get("num_frames") or 0) for t in ptrs)
        acc_f = sum(int(t.get("accepted_frames") or 0) for t in ptrs)
        w_sum = max(1, tot_f)
        mean_lk = sum(float(t.get("mean_likeness") or 0.0) * int(t.get("num_frames") or 0) for t in ptrs) / w_sum
        mean_gain = sum(float(t.get("mean_delta_gain") or 0.0) * int(t.get("num_frames") or 0) for t in ptrs) / w_sum
        mean_scan = sum(float(t.get("mean_s_scan") or 1.0) * int(t.get("num_frames") or 0) for t in ptrs) / w_sum
        cov_pct = round(100.0 * acc_f / w_sum, 1)
        change_pct = round(max(0.0, min(100.0, (1.0 - mean_scan) * 100.0)), 1)
        gain_pts = min(100.0, max(0.0, (mean_gain + 0.05) * 250.0))
        q_score = 0.65 * mean_lk + 0.20 * gain_pts + 0.15 * cov_pct
        grade = (
            "A+" if q_score >= 90.0 and mean_lk >= 88.0 else
            "A" if q_score >= 82.0 and mean_lk >= 80.0 else
            "B+" if q_score >= 75.0 and mean_lk >= 74.0 else
            "B" if q_score >= 66.0 else
            "C" if q_score >= 55.0 else "D"
        )
        sec = acc_f / max(fps, 1.0)
        summary = format_attribution_summary(pinfo["display_name"], len(ptrs), sec, fnames)
        attribution_summaries.append({
            "person_id": pid,
            "display_name": pinfo["display_name"],
            "summary": summary,
            "photo_count": len(fnames),
            "sample_photos": fnames[:10],
            "total_frames": tot_f,
            "accepted_frames": acc_f,
            "coverage_pct": cov_pct,
            "mean_likeness": round(mean_lk, 1),
            "mean_delta_gain": round(mean_gain, 4),
            "change_pct": change_pct,
            "grade": grade,
        })
        _emit(json_mode, {"event": "message", "level": "info", "text": summary})

    # Derive crisp tag
    base_tag = base_manifest.get("tag")
    if custom_tag:
        tag = custom_tag
    elif base_tag:
        tag = f"{base_tag} · anchored faces"
    else:
        tag = "anchored faces"

    manifest = {
        "id": run_id,
        "source_id": base_manifest["source_id"],
        "source_path": base_manifest["source_path"],
        "source_name": base_manifest["source_name"],
        "start_sec": base_manifest["start_sec"],
        "duration_sec": base_manifest["duration_sec"],
        "end_sec": base_manifest["end_sec"],
        "requested_duration_sec": base_manifest.get("requested_duration_sec", base_manifest["duration_sec"]),
        "requested_end_sec": base_manifest.get("requested_end_sec", base_manifest["end_sec"]),
        "fps": base_manifest.get("fps", timeline["true_fps"]),
        "preset": base_manifest.get("preset", "hq"),
        "preset_label": base_manifest.get("preset_label", "High Quality"),
        "stabilize": bool(base_manifest.get("stabilize", True)),
        "white_balance": bool(base_manifest.get("white_balance", True)),
        "crop_pillarbox": bool(base_manifest.get("crop_pillarbox", True)),
        "status": "complete",
        "resumable": False,
        "anchored_faces": True,
        "base_revamp_id": args.base_revamp_id,
        "stills_dir": review["stills_dir"],
        "mouth_preserve": round(mouth_preserve, 2),
        "attribution": attribution_summaries,
        "tag": tag,
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "restored_path": str(restored_mp4),
        "before_after_path": str(before_after_mp4),
        "has_audio": has_audio,
        "width": base_manifest.get("width", timeline["clean_2x_size"][0]),
        "height": base_manifest.get("height", timeline["clean_2x_size"][1]),
        "size": restored_mp4.stat().st_size,
        "before_after_size": before_after_mp4.stat().st_size if before_after_mp4.is_file() else 0,
        "elapsed_sec": round(time.perf_counter() - t_all, 2),
        "stats": rep["summary"],
    }
    manifest_path = run_dir / "manifest.json"
    write_json_atomic(manifest_path, manifest)

    _emit(json_mode, {
        "event": "result",
        "output": str(restored_mp4),
        "sidecar": str(manifest_path),
        "replaced": False,
        "results": manifest,
    })
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Still-photo-anchored face restoration on top of a revamped video.")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_ana = sub.add_parser("analyze", help="Index stills folder & match faces in a revamped video")
    p_ana.add_argument("--output_dir", type=Path, required=True)
    p_ana.add_argument("--base_revamp_id", type=str, required=True)
    p_ana.add_argument("--stills_dir", type=Path, required=True)
    p_ana.add_argument("--rescan_gallery", action="store_true")
    p_ana.add_argument("--progress", choices=("none", "json"), default="none")

    p_app = sub.add_parser("apply", help="Apply verified face anchoring onto a revamped video")
    p_app.add_argument("--output_dir", type=Path, required=True)
    p_app.add_argument("--base_revamp_id", type=str, required=True)
    p_app.add_argument("--analysis_id", type=str, required=True)
    p_app.add_argument("--decisions_json", type=str, default="{}")
    p_app.add_argument("--progress", choices=("none", "json"), default="none")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    json_mode = args.progress == "json"
    try:
        if args.cmd == "analyze":
            return run_analyze_command(args, json_mode)
        if args.cmd == "apply":
            return run_apply_command(args, json_mode)
        raise ValueError(f"Unknown command: {args.cmd}")
    except Exception as exc:
        _emit(json_mode, {"event": "error", "text": f"{type(exc).__name__}: {exc}"})
        print(f"anchor_cli failed: {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
