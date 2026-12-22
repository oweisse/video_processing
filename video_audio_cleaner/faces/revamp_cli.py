"""End-to-end CLI for FlashVSR v1.1 video revamp (Stage 1 clean -> Stabilize -> FlashVSR -> Mux & Compare).

Runs inside `.venvs/faces/bin/python` and speaks the GUI job queue's JSON event
stream (`--progress json`) so the Jobs drawer and Edit workspace show live progress
and real-time ETA.

Supports bounded checkpoint blocks (`--block_sec`, default 10 s), macOS sleep
prevention (`caffeinate -i`), free-disk pre-check, graceful cancel / crash salvage
(auto-publishing whatever contiguous prefix finished as a usable partial revamp),
and true resume (`--resume_run_id`).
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

from video_audio_cleaner.faces.revamp_checkpoint import (
    DEFAULT_BLOCK_SEC,
    MAX_BLOCK_SEC,
    MIN_BLOCK_SEC,
    BlockSpec,
    check_free_disk_space,
    contiguous_completed_prefix,
    load_checkpoint,
    write_json_atomic,
)
from video_audio_cleaner.faces.revamp_estimate import PRESETS
from video_audio_cleaner.faces.stages.s1_clean import run_stage1_clean
from video_audio_cleaner.faces.workers.flashvsr_nonface import (
    RevampCancelled,
    concat_block_videos,
    restore_nonface_flashvsr,
)


def _emit(json_mode: bool, payload: dict) -> None:
    if json_mode:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        sys.stdout.flush()


def _make_run_id(source_path: Path, start_sec: float, duration_sec: float, preset: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    h = hashlib.sha1(f"{source_path}:{start_sec:.3f}:{duration_sec:.3f}:{preset}:{stamp}".encode()).hexdigest()[:6]
    return f"revamp_{stamp}_{h}"


def _start_caffeinate() -> subprocess.Popen | None:
    """Prevent macOS idle sleep while this process is running."""
    if sys.platform != "darwin":
        return None
    exe = shutil.which("caffeinate")
    if not exe:
        return None
    try:
        return subprocess.Popen(
            [exe, "-i", "-w", str(os.getpid())],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return None


def _stop_caffeinate(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=2.0)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _extract_audio(src_video: Path, start_sec: float, duration_sec: float, out_m4a: Path) -> bool:
    """Extract original audio slice; returns False if the source has no audio stream."""
    probe = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "a:0",
            "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(src_video),
        ],
        capture_output=True,
        text=True,
        start_new_session=True,
    )
    if not probe.stdout.strip():
        return False
    tmp_m4a = out_m4a.with_name(out_m4a.stem + ".tmp" + out_m4a.suffix)
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-ss", f"{start_sec:.6f}", "-t", f"{duration_sec:.6f}",
            "-i", str(src_video),
            "-vn", "-c:a", "aac", "-b:a", "192k",
            str(tmp_m4a),
        ],
        check=True,
        start_new_session=True,
    )
    if tmp_m4a.is_file() and tmp_m4a.stat().st_size > 0:
        os.replace(tmp_m4a, out_m4a)
        return True
    tmp_m4a.unlink(missing_ok=True)
    return False


def _mux_audio(video_in: Path, audio_in: Path | None, video_out: Path) -> None:
    tmp_out = video_out.with_name(video_out.stem + ".tmp" + video_out.suffix)
    if audio_in is None or not audio_in.is_file():
        shutil.copy2(video_in, tmp_out)
        os.replace(tmp_out, video_out)
        return
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-i", str(video_in),
            "-i", str(audio_in),
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "copy", "-c:a", "copy", "-shortest",
            "-movflags", "+faststart",
            str(tmp_out),
        ],
        check=True,
        start_new_session=True,
    )
    os.replace(tmp_out, video_out)


def _build_side_by_side(
    clean_1x: Path,
    restored_video: Path,
    audio_m4a: Path | None,
    out_ba: Path,
    *,
    fps: float,
    start_sec: float,
    preset_label: str,
    max_frames: int | None = None,
    fast_encode: bool = False,
) -> None:
    """Render a frame-locked side-by-side Original | Revamped HD MP4 with original audio."""
    c1 = cv2.VideoCapture(str(clean_1x))
    c2 = cv2.VideoCapture(str(restored_video))
    ok1, f1 = c1.read()
    ok2, f2 = c2.read()
    if not ok1 or not ok2:
        c1.release()
        c2.release()
        raise RuntimeError("Could not read frames to build side-by-side comparison")

    sh, sw = f1.shape[:2]
    half_w = 960
    half_h = max(240, int(round(half_w * (sh / float(sw)) / 2.0)) * 2)
    if half_h > 960:
        half_h = 960
        half_w = max(320, int(round(half_h * (sw / float(sh)) / 2.0)) * 2)

    tmp_ba = out_ba.with_name(out_ba.stem + ".tmp" + out_ba.suffix)
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "rawvideo", "-pix_fmt", "bgr24",
        "-s", f"{half_w * 2}x{half_h}", "-r", f"{fps:.6f}",
        "-i", "-",
    ]
    if audio_m4a is not None and audio_m4a.is_file():
        cmd += ["-i", str(audio_m4a), "-map", "0:v:0", "-map", "1:a:0", "-c:a", "copy", "-shortest"]
    else:
        cmd += ["-map", "0:v:0", "-an"]
    x264_preset = "veryfast" if fast_encode else "fast"
    cmd += [
        "-c:v", "libx264", "-preset", x264_preset, "-crf", "17",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        str(tmp_ba),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    assert proc.stdin is not None

    idx = 0
    cur1, cur2 = f1, f2
    try:
        while True:
            left = cv2.resize(cur1, (half_w, half_h), interpolation=cv2.INTER_LANCZOS4)
            right = cv2.resize(cur2, (half_w, half_h), interpolation=cv2.INTER_AREA)
            t_cur = start_sec + idx / max(fps, 1.0)
            mm, ss = divmod(t_cur, 60.0)
            clock = f"{int(mm):d}:{ss:05.2f}"

            cv2.rectangle(left, (12, 12), (290, 46), (0, 0, 0), -1)
            cv2.putText(left, f"ORIGINAL  {clock}", (20, 36), cv2.FONT_HERSHEY_SIMPLEX, 0.68, (240, 240, 240), 2, cv2.LINE_AA)
            right_lbl = f"REVAMPED ({preset_label})  {clock}"
            cv2.rectangle(right, (12, 12), (min(half_w - 12, 28 + 13 * len(right_lbl)), 46), (0, 0, 0), -1)
            cv2.putText(right, right_lbl, (20, 36), cv2.FONT_HERSHEY_SIMPLEX, 0.68, (130, 255, 155), 2, cv2.LINE_AA)
            cv2.line(left, (half_w - 1, 0), (half_w - 1, half_h), (40, 40, 40), 2)

            proc.stdin.write(np.hstack([left, right]).tobytes())
            idx += 1
            if max_frames is not None and idx >= max_frames:
                break
            ok1, cur1 = c1.read()
            ok2, cur2 = c2.read()
            if not ok1 or not ok2:
                break
        proc.stdin.close()
        err = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
        rc = proc.wait()
    except Exception:
        proc.kill()
        proc.wait()
        tmp_ba.unlink(missing_ok=True)
        raise
    finally:
        c1.release()
        c2.release()
    if rc != 0:
        tmp_ba.unlink(missing_ok=True)
        raise RuntimeError(f"Side-by-side ffmpeg encode failed (rc={rc}): {err[-400:]}")
    os.replace(tmp_ba, out_ba)


def _materialize_output(
    *,
    run_id: str,
    run_dir: Path,
    s1_dir: Path,
    clean_1x: Path,
    source_path: Path,
    source_id: str,
    start_sec: float,
    requested_total_sec: float,
    completed_frames: int,
    total_frames: int,
    completed_blocks: int,
    total_blocks: int,
    block_paths: list[Path],
    true_fps: float,
    out_w: int,
    out_h: int,
    preset: str,
    preset_label: str,
    stabilize: bool,
    white_balance: bool,
    crop_pillarbox: bool,
    block_sec: float,
    tag: str | None,
    status: str,
    elapsed_sec: float,
    stats_dict: dict,
    json_mode: bool,
    raw_restored_override: Path | None = None,
    step_offset: int = 0,
    total_steps: int = 4,
    anchored_faces: bool = False,
    stills_dir: str | None = None,
    mouth_preserve: float | None = None,
    attribution: list[dict] | None = None,
) -> tuple[Path, Path, dict]:
    """Assemble completed blocks + original audio + side-by-side + manifest.json (complete or partial)."""
    is_partial = status != "complete"
    completed_sec = completed_frames / max(true_fps, 1.0)
    raw_restored = raw_restored_override or (run_dir / "restored_video_only.mp4")

    if raw_restored_override is None:
        concat_block_videos(block_paths, raw_restored)

    _emit(json_mode, {
        "event": "step", "index": 3 + step_offset, "total": total_steps,
        "title": "Saving partial video with audio" if is_partial else "Muxing original audio",
    })
    audio_m4a = run_dir / "orig_audio.m4a"
    has_audio = _extract_audio(source_path, start_sec, completed_sec, audio_m4a)
    restored_mp4 = run_dir / "restored.mp4"
    _mux_audio(raw_restored, audio_m4a if has_audio else None, restored_mp4)
    if raw_restored.exists() and raw_restored != restored_mp4:
        raw_restored.unlink(missing_ok=True)

    _emit(json_mode, {
        "event": "step", "index": 4 + step_offset, "total": total_steps,
        "title": "Building partial side-by-side preview" if is_partial else "Building side-by-side preview",
    })
    before_after_mp4 = run_dir / "before_after.mp4"
    _build_side_by_side(
        clean_1x,
        restored_mp4,
        audio_m4a if has_audio else None,
        before_after_mp4,
        fps=true_fps,
        start_sec=start_sec,
        preset_label=preset_label,
        max_frames=completed_frames,
        fast_encode=is_partial,
    )
    audio_m4a.unlink(missing_ok=True)

    # Clean up all checkpoint intermediates once 100% complete; keep them on partial so Resume is instant!
    if not is_partial:
        for tmp_name in ("clean.mov", "clean_preview.mp4", "clean_1x.mov"):
            (s1_dir / tmp_name).unlink(missing_ok=True)
        shutil.rmtree(run_dir / "blocks", ignore_errors=True)
        for cp_name in ("stabilization_matrices.npy", "checkpoint.json", "plan.json"):
            (run_dir / cp_name).unlink(missing_ok=True)

    manifest = {
        "id": run_id,
        "source_id": source_id,
        "source_path": str(source_path),
        "source_name": source_path.name,
        "start_sec": round(start_sec, 4),
        "duration_sec": round(completed_sec, 4),
        "end_sec": round(start_sec + completed_sec, 4),
        "requested_duration_sec": round(requested_total_sec, 4),
        "requested_end_sec": round(start_sec + requested_total_sec, 4),
        "fps": round(true_fps, 4),
        "preset": preset,
        "preset_label": preset_label,
        "stabilize": bool(stabilize),
        "white_balance": bool(white_balance),
        "crop_pillarbox": bool(crop_pillarbox),
        "block_sec": round(block_sec, 2),
        "status": "partial" if is_partial else "complete",
        "resumable": bool(is_partial),
        "anchored_faces": bool(anchored_faces),
        "stills_dir": stills_dir,
        "mouth_preserve": round(mouth_preserve, 2) if mouth_preserve is not None else None,
        "attribution": attribution or [],
        "completed_blocks": int(completed_blocks),
        "total_blocks": int(total_blocks),
        "completed_frames": int(completed_frames),
        "total_frames": int(total_frames),
        "tag": (tag or "").strip() or None,
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "restored_path": str(restored_mp4),
        "before_after_path": str(before_after_mp4),
        "has_audio": has_audio,
        "width": out_w,
        "height": out_h,
        "size": restored_mp4.stat().st_size,
        "before_after_size": before_after_mp4.stat().st_size,
        "elapsed_sec": round(elapsed_sec, 2),
        "stats": stats_dict,
    }
    manifest_path = run_dir / "manifest.json"
    write_json_atomic(manifest_path, manifest)
    return restored_mp4, manifest_path, manifest


def _publish_live_preview(
    *,
    run_id: str,
    run_dir: Path,
    source_path: Path,
    source_id: str,
    start_sec: float,
    requested_total_sec: float,
    true_fps: float,
    out_w: int,
    out_h: int,
    preset: str,
    preset_label: str,
    stabilize: bool,
    white_balance: bool,
    crop_pillarbox: bool,
    block_sec: float,
    tag: str | None,
    stills_dir: str | None,
    mouth_preserve: float | None,
    elapsed_sec: float,
) -> dict | None:
    """Fast (~0.2 s) atomic stream-copy of all contiguous completed blocks + audio for live preview."""
    plan_path = run_dir / "plan.json"
    if not plan_path.is_file():
        return None
    plan_data = json.loads(plan_path.read_text(encoding="utf-8"))
    blocks = [BlockSpec.from_dict(b) for b in plan_data.get("blocks", [])]
    cp = load_checkpoint(run_dir)
    if not cp or not blocks:
        return None
    pref_blocks, pref_frames, block_paths = contiguous_completed_prefix(
        run_dir, blocks, cp.get("completed_blocks", []),
    )
    if pref_blocks <= 0 or pref_frames <= 0 or not block_paths:
        return None

    completed_sec = pref_frames / max(true_fps, 1.0)
    total_frames = int(plan_data.get("total_frames") or sum(b.owned_frames for b in blocks))
    tmp_vid = run_dir / "preview_video_only.mp4"
    tmp_aud = run_dir / "preview_audio.m4a"
    restored_mp4 = run_dir / "restored.mp4"
    try:
        concat_block_videos(block_paths, tmp_vid)
        has_audio = _extract_audio(source_path, start_sec, completed_sec, tmp_aud)
        _mux_audio(tmp_vid, tmp_aud if has_audio else None, restored_mp4)
    finally:
        tmp_vid.unlink(missing_ok=True)
        tmp_aud.unlink(missing_ok=True)

    manifest = {
        "id": run_id,
        "source_id": source_id,
        "source_path": str(source_path),
        "source_name": source_path.name,
        "start_sec": round(start_sec, 4),
        "duration_sec": round(completed_sec, 4),
        "end_sec": round(start_sec + completed_sec, 4),
        "requested_duration_sec": round(requested_total_sec, 4),
        "requested_end_sec": round(start_sec + requested_total_sec, 4),
        "fps": round(true_fps, 4),
        "preset": preset,
        "preset_label": preset_label,
        "stabilize": bool(stabilize),
        "white_balance": bool(white_balance),
        "crop_pillarbox": bool(crop_pillarbox),
        "block_sec": round(block_sec, 2),
        "status": "in_progress",
        "resumable": True,
        "preview_rev": int(pref_blocks),
        "anchored_faces": False,
        "stills_dir": stills_dir,
        "mouth_preserve": round(mouth_preserve, 2) if mouth_preserve is not None else None,
        "attribution": [],
        "completed_blocks": int(pref_blocks),
        "total_blocks": len(blocks),
        "completed_frames": int(pref_frames),
        "total_frames": int(total_frames),
        "tag": (tag or "").strip() or None,
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "restored_path": str(restored_mp4),
        "before_after_path": str(run_dir / "before_after.mp4"),
        "has_audio": has_audio,
        "width": out_w,
        "height": out_h,
        "size": restored_mp4.stat().st_size,
        "before_after_size": 0,
        "elapsed_sec": round(elapsed_sec, 2),
        "stats": {},
    }
    write_json_atomic(run_dir / "manifest.json", manifest)
    return {
        "revamp_id": run_id,
        "source_id": source_id,
        "completed_blocks": int(pref_blocks),
        "total_blocks": len(blocks),
        "completed_sec": round(completed_sec, 2),
        "total_sec": round(requested_total_sec, 2),
        "restored_path": str(restored_mp4),
        "preview_rev": int(pref_blocks),
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Revamp a video stretch with FlashVSR v1.1.")
    p.add_argument("source", type=Path, help="Input source video path")
    p.add_argument("--output_dir", type=Path, required=True, help="Project output directory")
    p.add_argument("--source_id", type=str, required=True, help="Library source id")
    p.add_argument("--start", type=float, default=0.0, help="Start time in seconds")
    p.add_argument("--duration", type=float, required=True, help="Duration in seconds")
    p.add_argument("--preset", choices=sorted(PRESETS.keys()), default="hq")
    p.add_argument("--stabilize", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--white_balance", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--crop_pillarbox", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--block_sec", type=float, default=DEFAULT_BLOCK_SEC, help="Checkpoint block length in seconds")
    p.add_argument("--resume_run_id", type=str, default=None, help="Existing revamp run id to resume")
    p.add_argument("--stills_dir", type=Path, default=None, help="Optional folder of high-res still photos for combined face anchoring")
    p.add_argument("--mouth_preserve", type=float, default=0.42, help="Semantic lip preservation weight when anchoring faces")
    p.add_argument("--tag", type=str, default=None)
    p.add_argument("--progress", choices=("none", "json"), default="none")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    json_mode = args.progress == "json"
    source_path = args.source.expanduser().resolve()
    output_dir = args.output_dir.expanduser().resolve()
    cfg = PRESETS[args.preset]
    block_sec = max(MIN_BLOCK_SEC, min(MAX_BLOCK_SEC, float(args.block_sec)))

    resuming = bool(args.resume_run_id)
    stills_dir = args.stills_dir.expanduser().resolve() if args.stills_dir else None
    if stills_dir is not None and not stills_dir.is_dir():
        msg = f"Reference photos folder not found: {stills_dir}"
        _emit(json_mode, {"event": "error", "text": msg})
        print(msg, file=sys.stderr, flush=True)
        return 1
    total_steps = 5 if stills_dir is not None else 4
    run_id = args.resume_run_id.strip() if resuming else _make_run_id(source_path, args.start, args.duration, args.preset)
    run_dir = output_dir / "_video_revamp" / run_id
    s1_dir = run_dir / "s1"
    run_dir.mkdir(parents=True, exist_ok=True)

    # Disk space pre-check (D)
    has_space, free_gb, need_gb = check_free_disk_space(output_dir, args.duration, args.preset)
    if not has_space:
        msg = f"Not enough free disk space ({free_gb:.1f} GB free, need ~{need_gb:.1f} GB for this revamp)."
        _emit(json_mode, {"event": "error", "text": msg})
        print(msg, file=sys.stderr, flush=True)
        return 1

    # Graceful cancel flag via SIGINT / SIGTERM
    cancel_event = threading.Event()

    def _on_signal(signum, _frame):
        if not cancel_event.is_set():
            cancel_event.set()
            print(f"[revamp_cli] Received signal {signum}; stopping cleanly at next chunk boundary...", file=sys.stderr, flush=True)

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    caff = _start_caffeinate()
    t_all = time.perf_counter()

    # Track Stage 1 values for salvage if an exception / cancel occurs in Step 2
    clean_1x: Path | None = None
    true_fps: float = 25.0
    n_frames: int = 0
    total_sec: float = float(args.duration)
    out_w: int = 0
    out_h: int = 0

    def _try_salvage_partial(reason: str) -> dict | None:
        """If >= 1 contiguous block finished, auto-publish it as a usable resumable partial revamp."""
        plan_path = run_dir / "plan.json"
        if clean_1x is None or not clean_1x.is_file() or not plan_path.is_file():
            return None
        try:
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            cp = load_checkpoint(run_dir) or {}
            blocks = [BlockSpec.from_dict(b) for b in plan.get("blocks", [])]
            pref_b, pref_f, block_paths = contiguous_completed_prefix(
                run_dir, blocks, cp.get("completed_blocks", [])
            )
            if pref_b <= 0 or pref_f <= 0 or not block_paths:
                return None
            _emit(json_mode, {
                "event": "message",
                "level": "info",
                "text": f"{reason} — saving completed partial video ({pref_b}/{len(blocks)} blocks, {pref_f / max(true_fps, 1.0):.1f}/{total_sec:.1f} s)...",
            })
            restored_mp4, manifest_path, manifest = _materialize_output(
                run_id=run_id,
                run_dir=run_dir,
                s1_dir=s1_dir,
                clean_1x=clean_1x,
                source_path=source_path,
                source_id=args.source_id,
                start_sec=args.start,
                requested_total_sec=total_sec,
                completed_frames=pref_f,
                total_frames=n_frames,
                completed_blocks=pref_b,
                total_blocks=len(blocks),
                block_paths=block_paths,
                true_fps=true_fps,
                out_w=out_w,
                out_h=out_h,
                preset=args.preset,
                preset_label=cfg["label"],
                stabilize=args.stabilize,
                white_balance=args.white_balance,
                crop_pillarbox=args.crop_pillarbox,
                block_sec=float(plan.get("block_sec", block_sec)),
                tag=args.tag,
                status="partial",
                elapsed_sec=time.perf_counter() - t_all,
                stats_dict={
                    "frames": pref_f,
                    "requested_frames": n_frames,
                    "sync_best_lag": int(cp.get("sync_best_lag", 0)),
                    "sync_mae_lag0": float(cp.get("sync_mae_lag0", 0.0)),
                    "peak_mem_gb": float(cp.get("peak_mem_gb", 0.0)),
                    "infer_s": float(cp.get("infer_s", 0.0)),
                },
                json_mode=json_mode,
            )
            _emit(json_mode, {
                "event": "result",
                "output": str(restored_mp4),
                "sidecar": str(manifest_path),
                "replaced": False,
                "results": manifest,
            })
            return manifest
        except Exception as salvage_exc:
            print(f"[revamp_cli] Partial salvage failed: {salvage_exc}", file=sys.stderr, flush=True)
            return None

    try:
        # Step 1: Stage 1 clean (reused automatically on resume if s1/timeline.json + clean_1x.mov exist)
        tl_path = s1_dir / "timeline.json"
        cached_clean_1x = s1_dir / "clean_1x.mov"
        if resuming and tl_path.is_file() and cached_clean_1x.is_file():
            _emit(json_mode, {"event": "step", "index": 1, "total": total_steps, "title": "Reusing saved Stage 1 frames"})
            tl = json.loads(tl_path.read_text(encoding="utf-8"))
        else:
            _emit(json_mode, {"event": "step", "index": 1, "total": total_steps, "title": "De-duplicating & cropping tape frames"})
            _emit(json_mode, {
                "event": "progress", "prefix": "Prepare",
                "processed_sec": 0.0, "total_sec": round(args.duration, 2),
                "speed": None, "eta_sec": None,
            })
            tl = run_stage1_clean(
                source_path,
                s1_dir,
                args.start,
                args.duration,
                crop_pillarbox=args.crop_pillarbox,
                write_2x=False,
            )

        clean_1x = Path(tl["clean_1x_path"])
        true_fps = float(tl["true_fps"])
        w2, h2 = int(tl["clean_2x_size"][0]), int(tl["clean_2x_size"][1])
        scene_ids = [int(f["scene_id"]) for f in tl["frames"]]
        n_frames = len(scene_ids)
        total_sec = n_frames / max(true_fps, 1.0)

        if args.preset == "fast":
            out_w = min(w2, cfg["max_target_w"])
            out_h = min(h2, cfg["max_target_h"])
            ar = tl["clean_1x_size"][0] / float(tl["clean_1x_size"][1])
            if out_w / float(out_h) > ar:
                out_w = int(round(out_h * ar / 2.0)) * 2
            else:
                out_h = int(round(out_w / ar / 2.0)) * 2
        else:
            out_w, out_h = w2, h2

        _emit(json_mode, {
            "event": "message",
            "level": "info",
            "text": (
                f"{'Resuming' if resuming else 'Prepared'} {n_frames} unique frames at {true_fps:g} fps "
                f"({tl['clean_1x_size'][0]}×{tl['clean_1x_size'][1]} → {out_w}×{out_h}, checkpoints every {block_sec:g} s)"
            ),
        })

        # Step 2: Stabilize + white-balance + block-checkpointed FlashVSR streaming restoration
        _emit(json_mode, {"event": "step", "index": 2, "total": total_steps, "title": "Restoring video with FlashVSR v1.1"})
        t_stream0: float | None = None
        chunks_start = 0
        est_chunk_sec = 14.0 if args.preset == "hq" else 7.5

        def on_chunk(done_c: int, total_c: int, msg: str) -> None:
            nonlocal t_stream0, chunks_start
            if t_stream0 is None:
                t_stream0 = time.perf_counter()
                chunks_start = done_c
                rem_c = max(0, total_c - done_c)
                frac = max(0.02, min(0.99, done_c / max(1, total_c)))
                init_eta = round(max(1.0, rem_c * est_chunk_sec + (18.0 if rem_c > 0 else 0.0)), 1)
                _emit(json_mode, {
                    "event": "progress",
                    "prefix": msg,
                    "processed_sec": round(total_sec * frac, 2),
                    "total_sec": round(total_sec, 2),
                    "speed": f"{done_c}/{total_c} chunks",
                    "eta_sec": init_eta,
                })
                return
            elapsed = max(0.01, time.perf_counter() - t_stream0)
            frac = max(0.02, min(0.99, done_c / max(1, total_c)))
            session_done = max(0, done_c - chunks_start)
            rem_chunks = max(0, total_c - done_c)
            if session_done == 1 and rem_chunks > 0:
                sec_per_rem = min(elapsed * 0.45, est_chunk_sec * 1.2)
                eta = rem_chunks * sec_per_rem
            elif session_done > 1:
                eta = (elapsed / session_done) * rem_chunks
            else:
                eta = rem_chunks * est_chunk_sec
            _emit(json_mode, {
                "event": "progress",
                "prefix": msg,
                "processed_sec": round(total_sec * frac, 2),
                "total_sec": round(total_sec, 2),
                "speed": f"{done_c}/{total_c} chunks",
                "eta_sec": round(max(0.0, eta), 1),
            })

        def on_block_done(done_b: int, total_b: int, done_f: int, tot_f: int) -> None:
            _emit(json_mode, {
                "event": "message",
                "level": "info",
                "text": f"Checkpoint saved: block {done_b}/{total_b} ({done_f / max(true_fps, 1.0):.1f} / {tot_f / max(true_fps, 1.0):.1f} s)",
            })
            # Publish an atomic rolling preview after each completed block (~0.2 s stream-copy)
            # so the user can inspect completed progress side-by-side while remaining blocks run.
            if done_b < total_b or stills_dir is not None:
                try:
                    cp_ev = _publish_live_preview(
                        run_id=run_id,
                        run_dir=run_dir,
                        source_path=source_path,
                        source_id=args.source_id,
                        start_sec=float(args.start),
                        requested_total_sec=total_sec,
                        true_fps=true_fps,
                        out_w=out_w,
                        out_h=out_h,
                        preset=args.preset,
                        preset_label=cfg["label"],
                        stabilize=args.stabilize,
                        white_balance=args.white_balance,
                        crop_pillarbox=args.crop_pillarbox,
                        block_sec=block_sec,
                        tag=args.tag,
                        stills_dir=str(stills_dir) if stills_dir else None,
                        mouth_preserve=float(args.mouth_preserve) if stills_dir else None,
                        elapsed_sec=time.perf_counter() - t_all,
                    )
                    if cp_ev:
                        _emit(json_mode, {"event": "checkpoint", **cp_ev})
                except Exception as exc:
                    _emit(json_mode, {
                        "event": "message",
                        "level": "warning",
                        "text": f"Live preview refresh skipped after block {done_b}: {exc}",
                    })

        raw_restored = run_dir / "restored_video_only.mp4"
        stats = restore_nonface_flashvsr(
            clean_1x,
            raw_restored,
            scene_ids=scene_ids,
            out_size=(out_w, out_h),
            fps=true_fps,
            max_target_w=cfg["max_target_w"],
            max_target_h=cfg["max_target_h"],
            white_balance=args.white_balance,
            stabilize=args.stabilize,
            local_files_only=True,
            progress_cb=on_chunk,
            checkpoint_dir=run_dir,
            block_sec=block_sec,
            cancel_check=cancel_event.is_set,
            on_block_done=on_block_done,
        )

        plan_data = json.loads((run_dir / "plan.json").read_text(encoding="utf-8"))
        n_blocks = len(plan_data.get("blocks", [])) or 1
        final_video_in = raw_restored
        anchored_faces = False
        attribution_summaries: list[dict] = []
        extra_stats = dict(stats.__dict__)

        # Optional Step 3 (combined mode): Still-photo-anchored face restoration directly on FlashVSR output
        if stills_dir is not None:
            from video_audio_cleaner.faces.anchor_cli import (
                ensure_gallery,
                format_attribution_summary,
                suggest_merges,
            )
            from video_audio_cleaner.faces.stages.s2_s3_s4_analyze import run_stages_2_to_4
            from video_audio_cleaner.faces.stages.s5_restore import Stage5Cancelled, _release_memory, run_stage5_restore

            # Release FlashVSR CPU/Metal pages before loading face models
            _release_memory()
            _emit(json_mode, {"event": "step", "index": 3, "total": total_steps, "title": "Anchoring faces from high-res photos"})
            t_ana0 = time.perf_counter()

            def on_comb_ana_prog(done_i: int, tot_i: int, msg: str) -> None:
                elapsed_a = max(0.01, time.perf_counter() - t_ana0)
                frac_a = max(0.01, min(0.99, done_i / max(1, tot_i)))
                eta_a = (elapsed_a / frac_a) * max(0.0, 1.0 - frac_a) if done_i >= 15 else None
                # Allocate first 15% of Step 3 bar to face detection/matching, 85% to restoration
                _emit(json_mode, {
                    "event": "progress",
                    "prefix": msg,
                    "processed_sec": round(total_sec * (0.15 * frac_a), 2),
                    "total_sec": round(total_sec, 2),
                    "speed": msg,
                    "eta_sec": round(eta_a, 1) if eta_a is not None else None,
                })

            gallery, gdir = ensure_gallery(output_dir, stills_dir, progress_cb=on_comb_ana_prog)
            ana_dir = run_dir / "faces_analyze"
            t_ana0 = time.perf_counter()
            analysis = run_stages_2_to_4(tl, gallery, gdir, ana_dir, video_path=raw_restored, progress_cb=on_comb_ana_prog)
            merges = suggest_merges(gallery, min_sim=0.55)
            auto_merges = {pid: [m["person_id"] for m in cands] for pid, cands in merges.items()}

            t_face0 = time.perf_counter()

            def on_face_prog(done_f: int, total_f: int, msg: str) -> None:
                elapsed_f = max(0.01, time.perf_counter() - t_face0)
                frac_f = 0.15 + 0.84 * max(0.0, min(1.0, done_f / max(1, total_f)))
                eta_f = (elapsed_f / done_f) * max(0, total_f - done_f) if done_f >= 4 else max(2.0, total_f * 0.27)
                _emit(json_mode, {
                    "event": "progress",
                    "prefix": msg,
                    "processed_sec": round(total_sec * frac_f, 2),
                    "total_sec": round(total_sec, 2),
                    "speed": f"{done_f}/{total_f} faces",
                    "eta_sec": round(max(0.0, eta_f), 1),
                })

            face_dir = run_dir / "faces_stage5"
            try:
                face_rep = run_stage5_restore(
                    tl,
                    analysis,
                    gallery,
                    gdir,
                    face_dir,
                    base_video_path=raw_restored,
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
                    mouth_preserve=float(args.mouth_preserve),
                    temporal_weight=0.25,
                    erode_px=2,
                    feather_px=14,
                    min_face_w=48.0,
                    max_median_yaw=85.0,
                    merge_people=auto_merges,
                    progress_cb=on_face_prog,
                    cancel_check=cancel_event.is_set,
                )
            except Stage5Cancelled as exc:
                raise RevampCancelled(str(exc)) from exc
            people_by_id = {p["person_id"]: p for p in gallery["people"]}
            by_pid_tr: dict[str, list[dict]] = {}
            for tr in face_rep["per_track"]:
                by_pid_tr.setdefault(tr["person_id"], []).append(tr)
            for pid, ptrs in by_pid_tr.items():
                pinfo = people_by_id[pid]
                mids = [pid] + auto_merges.get(pid, [])
                fnames = list(dict.fromkeys(
                    f["filename"]
                    for mid in mids
                    for f in people_by_id[mid]["faces"]
                    if not f.get("outlier")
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
                sec = acc_f / max(true_fps, 1.0)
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

            if face_rep["summary"]["accepted_frames"] > 0:
                anchored_faces = True
                final_video_in = Path(face_rep["preview_mp4"])
                raw_restored.unlink(missing_ok=True)
            else:
                _emit(json_mode, {
                    "event": "message", "level": "warning",
                    "text": "No matched faces met the likeness threshold — keeping the FlashVSR HD video.",
                })
            extra_stats["faces"] = face_rep["summary"]
            shutil.rmtree(ana_dir, ignore_errors=True)

        restored_mp4, manifest_path, manifest = _materialize_output(
            run_id=run_id,
            run_dir=run_dir,
            s1_dir=s1_dir,
            clean_1x=clean_1x,
            source_path=source_path,
            source_id=args.source_id,
            start_sec=args.start,
            requested_total_sec=total_sec,
            completed_frames=n_frames,
            total_frames=n_frames,
            completed_blocks=n_blocks,
            total_blocks=n_blocks,
            block_paths=[],
            true_fps=true_fps,
            out_w=out_w,
            out_h=out_h,
            preset=args.preset,
            preset_label=cfg["label"],
            stabilize=args.stabilize,
            white_balance=args.white_balance,
            crop_pillarbox=args.crop_pillarbox,
            block_sec=float(plan_data.get("block_sec", block_sec)),
            tag=(args.tag or "").strip() or ("anchored faces" if anchored_faces else None),
            status="complete",
            elapsed_sec=time.perf_counter() - t_all,
            stats_dict=extra_stats,
            json_mode=json_mode,
            raw_restored_override=final_video_in,
            step_offset=1 if stills_dir is not None else 0,
            total_steps=total_steps,
            anchored_faces=anchored_faces,
            stills_dir=str(stills_dir) if stills_dir is not None else None,
            mouth_preserve=float(args.mouth_preserve) if stills_dir is not None else None,
            attribution=attribution_summaries,
        )
        if stills_dir is not None:
            shutil.rmtree(run_dir / "faces_stage5", ignore_errors=True)

        _emit(json_mode, {
            "event": "result",
            "output": str(restored_mp4),
            "sidecar": str(manifest_path),
            "replaced": False,
            "results": manifest,
        })
        return 0
    except RevampCancelled as exc:
        partial = _try_salvage_partial("Cancelled")
        if partial is not None:
            _emit(json_mode, {
                "event": "message",
                "level": "info",
                "text": (
                    f"Partial revamp ready ({partial['duration_sec']:.1f} / {partial['requested_duration_sec']:.1f} s). "
                    "Click Resume anytime to finish the rest."
                ),
            })
        else:
            _emit(json_mode, {"event": "message", "level": "info", "text": str(exc)})
        return 130
    except Exception as exc:
        partial = _try_salvage_partial(f"Stopped ({type(exc).__name__})")
        suffix = (
            f" Saved partial revamp ({partial['duration_sec']:.1f} / {partial['requested_duration_sec']:.1f} s) — click Resume to continue."
            if partial is not None
            else ""
        )
        _emit(json_mode, {"event": "error", "text": f"{type(exc).__name__}: {exc}{suffix}"})
        print(f"revamp_cli failed: {exc}", file=sys.stderr, flush=True)
        return 1
    finally:
        _stop_caffeinate(caff)


if __name__ == "__main__":
    raise SystemExit(main())
