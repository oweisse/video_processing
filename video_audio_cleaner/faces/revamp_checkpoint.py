"""Zero-ML block planning, atomic checkpointing, and disk-space helpers for Video Revamp.

Imported by both the main GUI server (`venv`, no PyTorch) and the FlashVSR worker
(`.venvs/faces`, PyTorch/MPS), so this module uses only the Python standard library.
"""
from __future__ import annotations

import json
import math
import os
import shutil
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Sequence


DEFAULT_BLOCK_SEC = 10.0
MIN_BLOCK_SEC = 5.0
MAX_BLOCK_SEC = 60.0
DEFAULT_PREROLL_FRAMES = 32   # ~1.28 s at 25 fps (> FlashVSR's 24-frame KV window)
DEFAULT_CROSSFADE_FRAMES = 4  # 4-frame exact-frame crossfade at intra-scene block seams


def flashvsr_aligned_and_chunks(n_frames: int) -> tuple[int, int]:
    """Return `(aligned_frames, num_streaming_chunks)` matching FlashVSRTinyLongPipeline."""
    n = max(1, int(n_frames))
    aligned = max(25, ((n + 3) // 8 + 1) * 8 + 1)
    if aligned - 4 < n:
        aligned += 8
    n_chunks = max(1, (aligned - 1) // 8 - 2)
    return aligned, n_chunks


@dataclass(frozen=True)
class BlockSpec:
    index: int
    scene_id: int
    start_frame: int     # owned start frame (inclusive)
    end_frame: int       # owned end frame (exclusive)
    infer_start: int     # inference start frame (start_frame - preroll)
    infer_end: int       # inference end frame (end_frame + tail_overlap)
    preroll: int         # leading context frames discarded after inference
    crossfade_in: int    # leading owned frames crossfaded with previous block's overlap
    tail_overlap: int    # trailing extra frames saved for next block's crossfade_in
    chunks: int          # exact FlashVSR streaming chunks for [infer_start, infer_end)

    @property
    def owned_frames(self) -> int:
        return self.end_frame - self.start_frame

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "BlockSpec":
        return cls(
            index=int(d["index"]),
            scene_id=int(d["scene_id"]),
            start_frame=int(d["start_frame"]),
            end_frame=int(d["end_frame"]),
            infer_start=int(d["infer_start"]),
            infer_end=int(d["infer_end"]),
            preroll=int(d["preroll"]),
            crossfade_in=int(d["crossfade_in"]),
            tail_overlap=int(d["tail_overlap"]),
            chunks=int(d["chunks"]),
        )


def scene_segments(scene_ids: Sequence[int]) -> list[tuple[int, int, int]]:
    """Group contiguous frame indices with identical scene_id into `(start, end, scene_id)`."""
    n = len(scene_ids)
    if n == 0:
        return []
    segs: list[tuple[int, int, int]] = []
    s0 = 0
    cur = int(scene_ids[0])
    for i in range(1, n):
        sid = int(scene_ids[i])
        if sid != cur:
            segs.append((s0, i, cur))
            s0 = i
            cur = sid
    segs.append((s0, n, cur))
    return segs


def plan_checkpoint_blocks(
    scene_ids: Sequence[int],
    *,
    fps: float = 25.0,
    block_sec: float = DEFAULT_BLOCK_SEC,
    preroll_frames: int = DEFAULT_PREROLL_FRAMES,
    crossfade_frames: int = DEFAULT_CROSSFADE_FRAMES,
) -> list[BlockSpec]:
    """Split a clip into scene-aware bounded checkpoint blocks.

    - Natural scene cuts always start a fresh block with `preroll = 0` (zero overlap cost).
    - Continuous scenes longer than `1.25 * block_sec` are subdivided evenly into blocks of
      at most `block_sec` so CPU RAM stays flat and worst-case lost work is bounded.
    - Intra-scene boundaries use a `preroll_frames` warm-up plus `crossfade_frames`
      exact-frame blend so seams are visually invisible.
    """
    if not scene_ids:
        return []
    clamped_sec = max(MIN_BLOCK_SEC, min(MAX_BLOCK_SEC, float(block_sec)))
    eff_fps = max(1.0, float(fps))
    block_frames = max(25, int(round(clamped_sec * eff_fps)))
    max_single = int(round(block_frames * 1.25))

    blocks: list[BlockSpec] = []
    idx = 0
    for s0, s1, sid in scene_segments(scene_ids):
        seg_len = s1 - s0
        if seg_len <= max_single:
            subs = [(s0, s1)]
        else:
            n_sub = max(2, int(math.ceil(seg_len / float(block_frames))))
            subs = []
            for j in range(n_sub):
                b0 = s0 + (j * seg_len) // n_sub
                b1 = s0 + ((j + 1) * seg_len) // n_sub
                if b1 > b0:
                    subs.append((b0, b1))

        for j, (b0, b1) in enumerate(subs):
            is_first = j == 0
            is_last = j == len(subs) - 1
            preroll = 0 if is_first else min(int(preroll_frames), b0 - s0)
            crossfade_in = 0 if is_first else min(int(crossfade_frames), preroll, b1 - b0)
            next_len = (subs[j + 1][1] - subs[j + 1][0]) if not is_last else 0
            tail_overlap = 0 if is_last else min(int(crossfade_frames), next_len)
            infer_start = b0 - preroll
            infer_end = b1 + tail_overlap
            _, n_chunks = flashvsr_aligned_and_chunks(infer_end - infer_start)
            blocks.append(
                BlockSpec(
                    index=idx,
                    scene_id=sid,
                    start_frame=b0,
                    end_frame=b1,
                    infer_start=infer_start,
                    infer_end=infer_end,
                    preroll=preroll,
                    crossfade_in=crossfade_in,
                    tail_overlap=tail_overlap,
                    chunks=n_chunks,
                )
            )
            idx += 1
    return blocks


def block_video_path(run_dir: Path, block_index: int) -> Path:
    return run_dir / "blocks" / f"block_{block_index:04d}.mp4"


def block_overlap_path(run_dir: Path, block_index: int) -> Path:
    return run_dir / "blocks" / f"block_{block_index:04d}_overlap.npy"


def write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def load_checkpoint(run_dir: Path) -> dict | None:
    cp = run_dir / "checkpoint.json"
    if not cp.is_file():
        return None
    try:
        data = json.loads(cp.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def contiguous_completed_prefix(
    run_dir: Path,
    blocks: Sequence[BlockSpec],
    completed_indices: set[int] | Sequence[int],
) -> tuple[int, int, list[Path]]:
    """Return `(completed_prefix_blocks, completed_prefix_frames, block_paths)` from block 0."""
    done_set = {int(i) for i in completed_indices}
    n_blocks = 0
    n_frames = 0
    paths: list[Path] = []
    for b in blocks:
        p = block_video_path(run_dir, b.index)
        if b.index not in done_set or not p.is_file() or p.stat().st_size <= 0:
            break
        n_blocks += 1
        n_frames += b.owned_frames
        paths.append(p)
    return n_blocks, n_frames, paths


def estimate_required_disk_gb(duration_sec: float, preset: str = "hq") -> float:
    """Conservative temp + final disk estimate (ProRes Stage-1 + blocks + final + side-by-side)."""
    mins = max(0.1, float(duration_sec) / 60.0)
    gb_per_min = 0.45 if preset == "hq" else 0.30
    return round(1.0 + mins * gb_per_min, 2)


def check_free_disk_space(target_dir: Path, duration_sec: float, preset: str = "hq") -> tuple[bool, float, float]:
    """Return `(has_enough_space, free_gb, needed_gb)` for `target_dir`."""
    probe = target_dir
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    usage = shutil.disk_usage(probe)
    free_gb = round(usage.free / (1024 ** 3), 2)
    need_gb = estimate_required_disk_gb(duration_sec, preset)
    return (free_gb >= need_gb, free_gb, need_gb)
