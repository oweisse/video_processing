"""Export an individual scene/stretch as a share-ready compressed MP4.

Combines:
  - Picture: Revamped HD / HD+Faces (`restored.mp4`) or original video
  - Audio: Selected cleaned voice (full or seamlessly crossfaded over partial overlap)
           or original audio, with optional -16 LUFS loudness leveling
  - Subtitles: Optional burned-in RTL/BiDi subtitles (via native macOS CoreText PNG
               overlays + FFmpeg overlay) and/or soft `mov_text` subtitle track
  - Compression: WhatsApp / Messaging, Google Photos (Balanced), or High Quality presets,
                 with optional strict MB file-size cap and short fade-in/out.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import probe as probe_mod
from . import sub_burn, subs
from .timeparse import format_time_filename

SCENE_PRESETS: dict[str, dict[str, Any]] = {
    "whatsapp": {
        "id": "whatsapp",
        "label": "WhatsApp / Messaging",
        "max_height": 720,
        "crf": 23,
        "hevc_crf": 25,
        "audio_kbps": 128,
        "est_mbps": 1.35,
        "description": "720p H.264 · fast & sharp for WhatsApp, iMessage, email (~12–20 MB for 2 min)",
    },
    "balanced": {
        "id": "balanced",
        "label": "Google Photos (Balanced)",
        "max_height": 1080,
        "crf": 21,
        "hevc_crf": 23,
        "audio_kbps": 160,
        "est_mbps": 2.6,
        "description": "1080p H.264 · visually crisp at ~6× smaller size (~35–50 MB for 2 min)",
    },
    "high": {
        "id": "high",
        "label": "High Quality",
        "max_height": None,
        "crf": 18,
        "hevc_crf": 20,
        "audio_kbps": 192,
        "est_mbps": 5.8,
        "description": "Full native resolution · near-master quality for TV or archiving",
    },
}


def _emit(json_mode: bool, payload: dict) -> None:
    if json_mode:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        sys.stdout.flush()


def sanitize_title(title: str, fallback: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", (title or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned[:96] if cleaned else fallback


def compute_target_size(
    src_w: int,
    src_h: int,
    sar: float = 1.0,
    max_height: int | None = None,
) -> tuple[int, int]:
    """Square-pixel display dimensions scaled down to max_height (never upscaled), even integers."""
    disp_w = max(2, int(round(src_w * (sar if sar and sar > 0 else 1.0) / 2.0)) * 2)
    disp_h = max(2, int(round(src_h / 2.0)) * 2)
    if max_height and disp_h > max_height:
        scale = max_height / float(disp_h)
        out_h = max(2, int(round(max_height / 2.0)) * 2)
        out_w = max(2, int(round(disp_w * scale / 2.0)) * 2)
        return out_w, out_h
    return disp_w, disp_h


def estimate_scene_export(
    duration_sec: float,
    *,
    src_w: int = 1568,
    src_h: int = 1280,
    sar: float = 1.0,
    preset: str = "whatsapp",
    codec: str = "h264",
    max_mb: float | None = None,
) -> dict[str, Any]:
    """Estimate output dimensions and file size for a scene export."""
    p = SCENE_PRESETS.get(preset, SCENE_PRESETS["whatsapp"])
    dur = max(0.5, float(duration_sec))
    out_w, out_h = compute_target_size(src_w, src_h, sar, p["max_height"])
    mbps = float(p["est_mbps"])
    # Scale heuristic bitrate gently with pixel count relative to 16:9 720p/1080p baseline
    if preset == "whatsapp":
        px_ratio = (out_w * out_h) / (1280.0 * 720.0)
    elif preset == "balanced":
        px_ratio = (out_w * out_h) / (1920.0 * 1080.0)
    else:
        px_ratio = (out_w * out_h) / (1568.0 * 1280.0)
    mbps *= max(0.55, min(1.45, px_ratio ** 0.7))
    if codec == "hevc":
        mbps *= 0.70
    est_bytes = int((mbps * 1_000_000 / 8.0 + (p["audio_kbps"] * 1000 / 8.0)) * dur)
    est_mb = round(est_bytes / (1024 * 1024), 1)
    capped = False
    if max_mb is not None and max_mb > 0 and est_mb > max_mb * 0.96:
        est_mb = round(max_mb * 0.94, 1)
        est_bytes = int(est_mb * 1024 * 1024)
        capped = True
    return {
        "preset": p["id"],
        "preset_label": p["label"],
        "codec": codec,
        "width": out_w,
        "height": out_h,
        "duration_sec": round(dur, 2),
        "est_bytes": est_bytes,
        "est_mb": est_mb,
        "capped": capped,
        "max_mb": max_mb,
        "presets": list(SCENE_PRESETS.values()),
    }


def load_stretch_cues(
    output_dir: Path,
    source_id: str,
    start_sec: float,
    end_sec: float,
    lang: str = "mixed",
) -> list[dict]:
    """Extract paced subtitle cues for [start_sec, end_sec] on the clip's 0-based clock."""
    spath = subs.doc_path(output_dir, source_id)
    if not spath.is_file():
        return []
    doc = subs.load(spath)
    clip = {"id": "scene", "source": source_id, "in_sec": float(start_sec), "out_sec": float(end_sec)}
    return subs.timeline_cues([clip], {source_id: doc}, lang=lang)


def _probe_video_dims(path: Path) -> tuple[int, int, float, float]:
    """Return (width, height, sar, fps) for a video file."""
    info = probe_mod.probe(str(path))
    v = info.get("video") or {}
    w = int(v.get("width") or 1280)
    h = int(v.get("height") or 720)
    sar = float(v.get("sar") or 1.0)
    fps = float(v.get("fps") or 25.0)
    return w, h, sar, fps


def _has_audio_stream(path: Path) -> bool:
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, start_new_session=True,
    )
    return bool(r.stdout.strip())


def _parse_out_time_us(line: str) -> float | None:
    if line.startswith("out_time_us="):
        try:
            return max(0.0, int(line.split("=", 1)[1].strip()) / 1_000_000.0)
        except ValueError:
            return None
    if line.startswith("out_time_ms="):
        try:
            return max(0.0, int(line.split("=", 1)[1].strip()) / 1_000_000.0)
        except ValueError:
            return None
    return None


def export_scene(
    *,
    source_path: Path,
    output_dir: Path,
    source_id: str,
    start_sec: float,
    end_sec: float,
    title: str = "",
    preset: str = "whatsapp",
    codec: str = "h264",
    max_mb: float | None = None,
    revamp_id: str | None = None,
    video_path: Path | None = None,
    video_start_sec: float = 0.0,
    picture_label: str = "Original video",
    cleaned_audio_path: Path | None = None,
    cleaned_audio_start_sec: float = 0.0,
    cleaned_audio_duration_sec: float = 0.0,
    audio_label: str = "Original sound",
    subtitle_lang: str | None = None,
    subtitle_mode: str = "none",  # "none" | "burn" | "soft" | "both"
    normalize_audio: bool = True,
    fade_sec: float = 0.3,
    json_mode: bool = False,
) -> dict[str, Any]:
    """Encode a single share-ready scene MP4 into <output_dir>/scenes/ with sidecar metadata."""
    source_path = Path(source_path).expanduser().resolve()
    output_dir = Path(output_dir).expanduser().resolve()
    duration = float(end_sec) - float(start_sec)
    if duration <= 0.1:
        raise ValueError("Scene duration must be greater than 0.1 s.")

    p = SCENE_PRESETS.get(preset)
    if p is None:
        raise ValueError(f"Unknown scene preset: {preset}")
    if codec not in ("h264", "hevc"):
        raise ValueError(f"Unknown codec: {codec}")
    if subtitle_mode not in ("none", "burn", "soft", "both"):
        raise ValueError(f"Unknown subtitle mode: {subtitle_mode}")

    vid_in = Path(video_path).expanduser().resolve() if video_path else source_path
    vid_offset = max(0.0, float(start_sec) - float(video_start_sec)) if video_path else float(start_sec)
    if not vid_in.is_file():
        raise FileNotFoundError(f"Video file not found: {vid_in}")

    src_w, src_h, sar, fps = _probe_video_dims(vid_in)
    out_w, out_h = compute_target_size(src_w, src_h, sar, p["max_height"])
    disp_w, disp_h = compute_target_size(src_w, src_h, sar, None)

    scenes_dir = output_dir / "scenes"
    scenes_dir.mkdir(parents=True, exist_ok=True)
    win_tag = f"{format_time_filename(start_sec)}-{format_time_filename(end_sec)}"
    safe_base = sanitize_title(title, f"{source_path.stem}_{win_tag}")
    # Include preset suffix only if same title already exists with a different preset, else keep clean name
    out_mp4 = scenes_dir / f"{safe_base}.mp4"
    if out_mp4.exists():
        # Check if an existing sidecar has the exact same parameters (safe overwrite) vs a different clip
        existing_sc = out_mp4.with_suffix(".scene.json")
        same_slot = False
        if existing_sc.is_file():
            try:
                old = json.loads(existing_sc.read_text(encoding="utf-8"))
                same_slot = (
                    old.get("source_id") == source_id
                    and abs(float(old.get("start_sec", -1)) - start_sec) < 0.2
                    and abs(float(old.get("end_sec", -1)) - end_sec) < 0.2
                    and old.get("preset") == preset
                )
            except (OSError, ValueError):
                same_slot = False
        if not same_slot:
            n = 2
            while (scenes_dir / f"{safe_base} ({n}).mp4").exists():
                n += 1
            out_mp4 = scenes_dir / f"{safe_base} ({n}).mp4"

    # Determine subtitle cues if requested
    sub_cues: list[dict] = []
    if subtitle_mode != "none" and subtitle_lang in ("mixed", "en", "he"):
        sub_cues = load_stretch_cues(output_dir, source_id, start_sec, end_sec, lang=subtitle_lang)

    tmp_work = Path(tempfile.mkdtemp(prefix="vac_scene_"))
    tmp_mp4 = out_mp4.with_name(out_mp4.stem + ".tmp.mp4")
    try:
        concat_sub: Path | None = None
        srt_path: Path | None = None
        if sub_cues:
            if subtitle_mode in ("burn", "both"):
                _emit(json_mode, {"event": "step", "index": 1, "total": 2, "title": f"Rendering {len(sub_cues)} subtitle overlays"})
                concat_sub = sub_burn.build_burnin_concat(sub_cues, duration, out_w, out_h, tmp_work / "subs")
            if subtitle_mode in ("soft", "both"):
                srt_path = tmp_work / "subtitles.srt"
                srt_path.write_text(subs.to_srt(sub_cues, direction_marks=True), encoding="utf-8")

        step_idx = 2 if concat_sub else 1
        step_tot = 2 if concat_sub else 1
        _emit(json_mode, {"event": "step", "index": step_idx, "total": step_tot, "title": f"Compressing scene ({p['label']})"})

        cmd: list[str] = ["ffmpeg", "-y", "-v", "error", "-progress", "pipe:1", "-nostats"]
        # Input 0: Video stream
        cmd += ["-ss", f"{vid_offset:.6f}", "-t", f"{duration:.6f}", "-i", str(vid_in)]
        next_idx = 1

        # Audio inputs (clean full / partial splice / original fallback)
        clean_p = Path(cleaned_audio_path).expanduser().resolve() if cleaned_audio_path else None
        has_clean = bool(clean_p and clean_p.is_file() and cleaned_audio_duration_sec > 0.1)
        clean_a = float(cleaned_audio_start_sec)
        clean_b = clean_a + float(cleaned_audio_duration_sec)
        ov_a = max(start_sec, clean_a) if has_clean else 0.0
        ov_b = min(end_sec, clean_b) if has_clean else 0.0
        has_overlap = has_clean and (ov_b - ov_a > 0.1)
        full_clean = has_overlap and (ov_a <= start_sec + 0.08) and (ov_b >= end_sec - 0.08)

        filter_parts: list[str] = []
        audio_map: str | None = None

        # Video filter chain
        v_chain = ["[0:v:0]"]
        v_ops = []
        if abs(sar - 1.0) > 0.005:
            v_ops.append(f"scale={disp_w}:{disp_h}:flags=lanczos,setsar=1")
        else:
            v_ops.append("setsar=1")
        if out_w != disp_w or out_h != disp_h:
            v_ops.append(f"scale={out_w}:{out_h}:flags=lanczos")
        v_base_label = "[vbase]"
        filter_parts.append(f"{''.join(v_chain)}{','.join(v_ops)}{v_base_label}")

        cur_v = v_base_label
        if concat_sub is not None:
            sub_idx = next_idx
            next_idx += 1
            cmd += ["-f", "concat", "-safe", "0", "-i", str(concat_sub)]
            filter_parts.append(f"{cur_v}[{sub_idx}:v:0]overlay=0:0:shortest=1:eof_action=pass[vsub]")
            cur_v = "[vsub]"

        fade_d = float(fade_sec or 0.0)
        if fade_d > 0.02 and duration > fade_d * 3.0:
            out_st = max(0.0, duration - fade_d)
            filter_parts.append(
                f"{cur_v}fade=t=in:st=0:d={fade_d:.3f},fade=t=out:st={out_st:.3f}:d={fade_d:.3f},format=yuv420p[vout]"
            )
        else:
            filter_parts.append(f"{cur_v}format=yuv420p[vout]")

        # Audio filter chain
        orig_has_audio = _has_audio_stream(source_path)
        a_norm = "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"
        if full_clean and clean_p is not None:
            a_idx = next_idx
            next_idx += 1
            a_off = max(0.0, start_sec - clean_a)
            cmd += ["-ss", f"{a_off:.6f}", "-t", f"{duration:.6f}", "-i", str(clean_p)]
            filter_parts.append(f"[{a_idx}:a:0]{a_norm}[araw]")
            audio_map = "[aout]"
        elif has_overlap and clean_p is not None and orig_has_audio:
            # Seamless 2- or 3-segment splice: original pre + cleaned voice + original post
            seg_labels: list[str] = []
            seg_durs: list[float] = []
            if ov_a - start_sec > 0.08:
                i_pre = next_idx
                next_idx += 1
                d_pre = ov_a - start_sec
                cmd += ["-ss", f"{start_sec:.6f}", "-t", f"{d_pre:.6f}", "-i", str(source_path)]
                filter_parts.append(f"[{i_pre}:a:0]{a_norm}[apre]")
                seg_labels.append("[apre]")
                seg_durs.append(d_pre)
            i_mid = next_idx
            next_idx += 1
            d_mid = ov_b - ov_a
            cmd += ["-ss", f"{max(0.0, ov_a - clean_a):.6f}", "-t", f"{d_mid:.6f}", "-i", str(clean_p)]
            filter_parts.append(f"[{i_mid}:a:0]{a_norm}[amid]")
            seg_labels.append("[amid]")
            seg_durs.append(d_mid)
            if end_sec - ov_b > 0.08:
                i_post = next_idx
                next_idx += 1
                d_post = end_sec - ov_b
                cmd += ["-ss", f"{ov_b:.6f}", "-t", f"{d_post:.6f}", "-i", str(source_path)]
                filter_parts.append(f"[{i_post}:a:0]{a_norm}[apost]")
                seg_labels.append("[apost]")
                seg_durs.append(d_post)
            if len(seg_labels) == 1:
                filter_parts.append(f"{seg_labels[0]}acopy[araw]")
            else:
                # Join segments cleanly with short crossfade (0.04s) when segments are long enough
                cur_a = seg_labels[0]
                for k in range(1, len(seg_labels)):
                    nxt_a = seg_labels[k]
                    out_lbl = "[araw]" if k == len(seg_labels) - 1 else f"[ajoin{k}]"
                    cf = min(0.04, seg_durs[k - 1] * 0.25, seg_durs[k] * 0.25)
                    if cf >= 0.01:
                        filter_parts.append(f"{cur_a}{nxt_a}acrossfade=d={cf:.3f}:c1=tri:c2=tri{out_lbl}")
                    else:
                        filter_parts.append(f"{cur_a}{nxt_a}concat=n=2:v=0:a=1{out_lbl}")
                    cur_a = out_lbl
            audio_map = "[aout]"
        elif orig_has_audio:
            a_idx = next_idx
            next_idx += 1
            cmd += ["-ss", f"{start_sec:.6f}", "-t", f"{duration:.6f}", "-i", str(source_path)]
            filter_parts.append(f"[{a_idx}:a:0]{a_norm}[araw]")
            audio_map = "[aout]"

        if audio_map is not None:
            a_ops: list[str] = []
            if normalize_audio:
                a_ops.append("loudnorm=I=-16:TP=-1.5:LRA=11")
            if fade_d > 0.02 and duration > fade_d * 3.0:
                out_st = max(0.0, duration - fade_d)
                a_ops.append(f"afade=t=in:st=0:d={fade_d:.3f}")
                a_ops.append(f"afade=t=out:st={out_st:.3f}:d={fade_d:.3f}")
            if a_ops:
                filter_parts.append(f"[araw]{','.join(a_ops)}[aout]")
            else:
                filter_parts.append("[araw]acopy[aout]")

        # Soft subtitle input if requested
        srt_idx: int | None = None
        if srt_path is not None and srt_path.is_file():
            srt_idx = next_idx
            next_idx += 1
            cmd += ["-i", str(srt_path)]

        cmd += ["-filter_complex", ";".join(filter_parts), "-map", "[vout]"]
        if audio_map is not None:
            cmd += ["-map", audio_map]
        else:
            cmd += ["-an"]
        if srt_idx is not None:
            iso_lang = {"en": "eng", "he": "heb"}.get(subtitle_lang or "mixed", "und")
            cmd += ["-map", f"{srt_idx}:0", "-c:s", "mov_text", f"-metadata:s:s:0", f"language={iso_lang}"]

        # Video codec & bitrate / CRF selection
        a_kbps = int(p["audio_kbps"])
        v_codec = "libx265" if codec == "hevc" else "libx264"
        cmd += ["-c:v", v_codec, "-preset", "medium"]
        if codec == "hevc":
            cmd += ["-tag:v", "hvc1"]
        else:
            cmd += ["-profile:v", "high", "-level:v", "4.1"]

        if max_mb is not None and max_mb > 0:
            # Constrained bitrate targeting ~93% of max_mb to guarantee container + audio overhead stays under cap
            target_total_kbps = (float(max_mb) * 8192.0 * 0.93) / duration
            if target_total_kbps < a_kbps + 220:
                a_kbps = min(a_kbps, 96)
            v_kbps = max(220, int(target_total_kbps - a_kbps))
            cmd += [
                "-b:v", f"{v_kbps}k",
                "-maxrate", f"{int(v_kbps * 1.25)}k",
                "-bufsize", f"{int(v_kbps * 2.0)}k",
            ]
        else:
            crf = int(p["hevc_crf"] if codec == "hevc" else p["crf"])
            cmd += ["-crf", str(crf)]

        if audio_map is not None:
            cmd += ["-c:a", "aac", "-b:a", f"{a_kbps}k", "-ar", "48000"]

        cmd += ["-movflags", "+faststart", "-shortest", str(tmp_mp4)]

        t0 = time.perf_counter()
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
        )
        assert proc.stdout is not None
        last_emit = 0.0
        for line in proc.stdout:
            sec = _parse_out_time_us(line.strip())
            if sec is None:
                continue
            now = time.perf_counter()
            if now - last_emit >= 0.35 or sec >= duration - 0.05:
                last_emit = now
                elapsed = max(0.05, now - t0)
                spd = sec / elapsed
                eta = max(0.0, (duration - sec) / spd) if spd > 0.05 else None
                _emit(json_mode, {
                    "event": "progress",
                    "processed_sec": round(min(duration, sec), 2),
                    "total_sec": round(duration, 2),
                    "speed": f"{spd:.1f}x" if spd > 0 else None,
                    "eta_sec": round(eta, 1) if eta is not None else None,
                })
        err = proc.stderr.read() if proc.stderr else ""
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError(f"Scene export ffmpeg failed (rc={rc}): {err[-500:]}")

        os.replace(tmp_mp4, out_mp4)
        elapsed_total = round(time.perf_counter() - t0, 2)
        size_bytes = out_mp4.stat().st_size

        scene_id = "scene_" + hashlib.sha1(f"{out_mp4.name}:{time.time()}".encode()).hexdigest()[:10]
        cleaned_cov_sec = round(max(0.0, ov_b - ov_a), 2) if has_overlap else 0.0
        sidecar = {
            "id": scene_id,
            "title": title.strip() or out_mp4.stem,
            "file": out_mp4.name,
            "path": str(out_mp4),
            "source_id": source_id,
            "source_path": str(source_path),
            "source_name": source_path.name,
            "start_sec": round(float(start_sec), 3),
            "end_sec": round(float(end_sec), 3),
            "duration_sec": round(duration, 3),
            "preset": p["id"],
            "preset_label": p["label"],
            "codec": codec,
            "max_mb": max_mb,
            "revamp_id": revamp_id,
            "picture_label": picture_label,
            "audio_label": audio_label,
            "cleaned_coverage_sec": cleaned_cov_sec,
            "subtitle_lang": subtitle_lang if sub_cues else None,
            "subtitle_mode": subtitle_mode if sub_cues else "none",
            "subtitle_cues": len(sub_cues),
            "normalize_audio": bool(normalize_audio),
            "fade_sec": round(fade_d, 2),
            "width": out_w,
            "height": out_h,
            "fps": round(fps, 3),
            "size": size_bytes,
            "elapsed_sec": elapsed_total,
            "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        sc_path = out_mp4.with_suffix(".scene.json")
        sc_tmp = sc_path.with_suffix(".scene.json.tmp")
        sc_tmp.write_text(json.dumps(sidecar, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(sc_tmp, sc_path)

        _emit(json_mode, {
            "event": "result",
            "output": str(out_mp4),
            "sidecar": str(sc_path),
            "scene_id": scene_id,
            "size": size_bytes,
            "elapsed_sec": elapsed_total,
        })
        return sidecar
    except Exception:
        tmp_mp4.unlink(missing_ok=True)
        raise
    finally:
        shutil.rmtree(tmp_work, ignore_errors=True)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Export a single scene/stretch as a share-ready compressed MP4.")
    p.add_argument("source_path", help="Path to original source video")
    p.add_argument("--output_dir", required=True, help="Library output directory")
    p.add_argument("--source_id", required=True, help="Source video ID")
    p.add_argument("--start", type=float, required=True, help="Start time in source seconds")
    p.add_argument("--end", type=float, required=True, help="End time in source seconds")
    p.add_argument("--title", default="", help="Friendly scene title / filename")
    p.add_argument("--preset", choices=list(SCENE_PRESETS.keys()), default="whatsapp")
    p.add_argument("--codec", choices=["h264", "hevc"], default="h264")
    p.add_argument("--max_mb", type=float, default=None, help="Optional strict max file size in MB")
    p.add_argument("--revamp_id", default=None)
    p.add_argument("--video_path", default=None, help="Revamped video file to use for picture")
    p.add_argument("--video_start_sec", type=float, default=0.0)
    p.add_argument("--picture_label", default="Original video")
    p.add_argument("--cleaned_audio_path", default=None)
    p.add_argument("--cleaned_audio_start_sec", type=float, default=0.0)
    p.add_argument("--cleaned_audio_duration_sec", type=float, default=0.0)
    p.add_argument("--audio_label", default="Original sound")
    p.add_argument("--subtitle_lang", choices=["mixed", "en", "he"], default=None)
    p.add_argument("--subtitle_mode", choices=["none", "burn", "soft", "both"], default="none")
    p.add_argument("--normalize_audio", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--fade_sec", type=float, default=0.3)
    p.add_argument("--progress", choices=["none", "json"], default="none")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    json_mode = args.progress == "json"
    try:
        export_scene(
            source_path=Path(args.source_path),
            output_dir=Path(args.output_dir),
            source_id=args.source_id,
            start_sec=args.start,
            end_sec=args.end,
            title=args.title,
            preset=args.preset,
            codec=args.codec,
            max_mb=args.max_mb,
            revamp_id=args.revamp_id,
            video_path=Path(args.video_path) if args.video_path else None,
            video_start_sec=args.video_start_sec,
            picture_label=args.picture_label,
            cleaned_audio_path=Path(args.cleaned_audio_path) if args.cleaned_audio_path else None,
            cleaned_audio_start_sec=args.cleaned_audio_start_sec,
            cleaned_audio_duration_sec=args.cleaned_audio_duration_sec,
            audio_label=args.audio_label,
            subtitle_lang=args.subtitle_lang,
            subtitle_mode=args.subtitle_mode,
            normalize_audio=args.normalize_audio,
            fade_sec=args.fade_sec,
            json_mode=json_mode,
        )
        return 0
    except Exception as exc:
        _emit(json_mode, {"event": "error", "text": str(exc)})
        if not json_mode:
            print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
