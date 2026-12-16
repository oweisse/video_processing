"""Local Vision-Language Model (Qwen3-VL-8B-Instruct-8bit MLX) Frame Integrity Verifier.

Provides a fundamental semantic & anatomical verification gate that pixel-level metrics alone
cannot replace: detects double noses, double eyes/mouths, double/split fingertips, overlapping
ghosted limbs, detached facial features, hallucinated objects, and mangled/missing props by
inspecting high-resolution zoomed crops side-by-side against the original source frame.

Runs 100% locally on Apple Silicon via MLX (~9.5 GB weights, ~1.5-2.5 s per crop, zero network).
"""
from __future__ import annotations

import argparse
import gc
import json
import re
import tempfile
import time
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw

DEFAULT_VLM_REPO = "mlx-community/Qwen3-VL-8B-Instruct-8bit"

VERIFY_PAIR_PROMPT = """You are a strict visual QA inspector auditing an AI-restored video frame crop.
The image shows TWO panels side by side:
- LEFT panel: the original blurry vintage film frame (ground truth for what objects and poses exist).
- RIGHT panel: the AI-restored high-resolution version of the EXACT same region.

Inspect the RIGHT panel carefully for ANY severe AI restoration defects:
1. double_exposure: Any ghosted, semi-transparent, or overlapping duplicate features (for example: two noses, two mouths, two eyes, double fingertips, double fingernails, double hands, or double overlapping outlines of a face/finger/microphone).
2. anatomy_broken: Extra/split/fused/melted fingers, detached or distorted nose/face/lips, or grotesque hand anatomy.
3. object_error: Objects hallucinated/invented in the RIGHT panel that do NOT exist in the LEFT panel (e.g. an extra microphone), OR a real object clearly visible in the LEFT panel (like a handheld microphone or gold ring) disappearing or turning into weird crumpled foil/fluff/garbage.

Ignore minor natural sharpness differences, film grain removal, or normal lighting/color cleanup — ONLY flag genuine visual defects that a human viewer would notice as broken or unnatural.

Reply ONLY with valid JSON matching this exact schema:
{
  "pass": true or false,
  "severity": "none" or "minor" or "severe",
  "double_exposure": true or false,
  "anatomy_broken": true or false,
  "object_error": true or false,
  "flaws": ["short concrete description of each defect, empty list if none"]
}"""


class LocalVLMVerifier:
    """Self-contained local Qwen3-VL-8B-Instruct-8bit MLX verifier."""

    def __init__(self, repo: str = DEFAULT_VLM_REPO):
        self.repo = repo
        self._model = None
        self._processor = None
        self._config = None

    def load(self) -> None:
        if self._model is not None:
            return
        from huggingface_hub import snapshot_download
        from mlx_vlm import load
        from mlx_vlm.utils import load_config

        t0 = time.time()
        path = snapshot_download(self.repo, local_files_only=True)
        self._model, self._processor = load(path)
        self._config = load_config(path)
        print(f"[VLM Verifier] loaded {self.repo} in {time.time() - t0:.1f}s", flush=True)

    def unload(self) -> None:
        self._model = None
        self._processor = None
        self._config = None
        gc.collect()
        try:
            import mlx.core as mx
            mx.clear_cache()
        except Exception:
            pass

    @staticmethod
    def make_pair_image(src_crop_rgb: np.ndarray, out_crop_rgb: np.ndarray, size: int = 448) -> np.ndarray:
        """Build a clean side-by-side [ORIGINAL | RESTORED] comparison image for the VLM."""
        s = cv2.resize(src_crop_rgb, (size, size), interpolation=cv2.INTER_AREA)
        o = cv2.resize(out_crop_rgb, (size, size), interpolation=cv2.INTER_AREA)
        gap = np.full((size, 6, 3), 255, dtype=np.uint8)
        pair = np.hstack([s, gap, o])
        pil = Image.fromarray(pair)
        dr = ImageDraw.Draw(pil)
        dr.rectangle([4, 4, 118, 26], fill=(0, 0, 0))
        dr.text((10, 8), "ORIGINAL", fill=(180, 220, 255))
        dr.rectangle([size + 10, 4, size + 124, 26], fill=(0, 0, 0))
        dr.text((size + 16, 8), "RESTORED", fill=(140, 255, 140))
        return np.array(pil)

    def inspect_pair(
        self,
        src_crop_rgb: np.ndarray,
        out_crop_rgb: np.ndarray,
        *,
        label: str = "",
        size: int = 448,
        max_tokens: int = 260,
    ) -> dict:
        from mlx_vlm import generate
        from mlx_vlm.prompt_utils import apply_chat_template

        self.load()
        t0 = time.time()
        pair = self.make_pair_image(src_crop_rgb, out_crop_rgb, size=size)
        with tempfile.TemporaryDirectory() as tmp:
            img_p = Path(tmp) / "pair.jpg"
            Image.fromarray(pair).save(img_p, quality=94)
            prompt = apply_chat_template(self._processor, self._config, VERIFY_PAIR_PROMPT, num_images=1)
            res = generate(
                self._model, self._processor, prompt,
                image=[str(img_p)], max_tokens=max_tokens, temperature=0.0, verbose=False,
            )
        text = res.text if hasattr(res, "text") else str(res)
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            parsed = {
                "pass": False,
                "severity": "minor",
                "double_exposure": False,
                "anatomy_broken": False,
                "object_error": False,
                "flaws": [f"unparseable_vlm_output: {text[:160]}"],
            }
        else:
            raw = m.group(0)
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = json.loads(re.sub(r",\s*([}\]])", r"\1", raw))
        parsed["label"] = label
        parsed["elapsed_sec"] = round(time.time() - t0, 2)
        # Hard rule: any double_exposure, anatomy_broken, or object_error forces pass=False
        if parsed.get("double_exposure") or parsed.get("anatomy_broken") or parsed.get("object_error"):
            parsed["pass"] = False
        return parsed


def audit_video_with_vlm(
    src_frames: list[np.ndarray],
    out_frames: list[np.ndarray],
    report_meta: dict,
    *,
    fps: float = 25.0,
    save_sheet_path: Path | None = None,
) -> dict:
    """Run targeted VLM inspection on the highest-risk crops of a restored video:
    1. Every primary transition midpoint (face/center/hand crops where double exposures happen!)
    2. Top-4 worst ghost-flagged tiles (expanded to 448x448 context crops)
    3. Top-3 worst Flow-EPE tiles (expanded to 448x448 context crops)
    """
    n = min(len(src_frames), len(out_frames))
    h, w = out_frames[0].shape[:2]

    def _expand_box(box: list[int], ctx: int = 440) -> tuple[int, int, int, int]:
        cx = (box[0] + box[2]) // 2
        cy = (box[1] + box[3]) // 2
        x0 = max(0, min(w - ctx, cx - ctx // 2))
        y0 = max(0, min(h - ctx, cy - ctx // 2))
        return (x0, y0, min(w, x0 + ctx), min(h, y0 + ctx))

    # Collect unique (frame, box, reason) inspection targets
    targets: list[tuple[int, tuple[int, int, int, int], str]] = []
    seen_keys: set[tuple[int, int, int]] = set()

    def _add(fi: int, box: tuple[int, int, int, int], reason: str) -> None:
        if fi < 0 or fi >= n:
            return
        k = (fi // 3, box[0] // 200, box[1] // 200)
        if k in seen_keys:
            return
        seen_keys.add(k)
        targets.append((fi, box, reason))

    # 1. Every transition midpoint: inspect upper-left face/head zone, center-lower hands/finger zone, center-right mic/hand zone
    pair_mids = report_meta.get("pair_midpoints") or {}
    for pair_name, mid_val in pair_mids.items():
        fi = int(round(float(mid_val)))
        _add(fi, (int(w * 0.08), int(h * 0.08), int(w * 0.42), int(h * 0.50)), f"transition_{pair_name}_left_head")
        _add(fi, (int(w * 0.24), int(h * 0.55), int(w * 0.62), int(h * 0.95)), f"transition_{pair_name}_hands_lower")
        _add(fi, (int(w * 0.52), int(h * 0.25), int(w * 0.94), int(h * 0.72)), f"transition_{pair_name}_right_mid")

    # 2. Top ghost flaws
    for fl in (report_meta.get("double_exposure_grade", {}).get("top_flaws") or [])[:4]:
        if float(fl.get("worst_tile_ghost", 0)) >= 12.0:
            _add(int(fl["frame"]), _expand_box(fl["tile_box"]), f"ghost_f{fl['frame']}_g{fl['worst_tile_ghost']}")

    # 3. Top Flow EPE flaws
    for fl in (report_meta.get("motion_flow_grade", {}).get("top_flow_flaws") or [])[:3]:
        if float(fl.get("worst_tile_epe_px", 0)) >= 10.0:
            _add(int(fl["frame"]), _expand_box(fl["tile_box"]), f"epe_f{fl['frame']}_e{fl['worst_tile_epe_px']}")

    verifier = LocalVLMVerifier()
    results = []
    sheet_rows = []
    try:
        for fi, (x0, y0, x1, y1), reason in targets:
            src_r = cv2.resize(src_frames[fi], (w, h), interpolation=cv2.INTER_LANCZOS4) if src_frames[fi].shape[:2] != (h, w) else src_frames[fi]
            res = verifier.inspect_pair(src_r[y0:y1, x0:x1], out_frames[fi][y0:y1, x0:x1], label=f"f{fi:03d} ({fi/fps:.2f}s) {reason}")
            res["frame"] = fi
            res["time_s"] = round(fi / max(fps, 1.0), 2)
            res["box"] = [x0, y0, x1, y1]
            res["reason"] = reason
            results.append(res)
            status = "PASS" if res["pass"] else f"FAIL ({res.get('severity')})"
            print(f"  [VLM] {res['label']} -> {status}: {res.get('flaws')}", flush=True)

            if save_sheet_path is not None and not res["pass"]:
                pair_img = verifier.make_pair_image(src_r[y0:y1, x0:x1], out_frames[fi][y0:y1, x0:x1], size=320)
                pil = Image.fromarray(pair_img)
                dr = ImageDraw.Draw(pil)
                dr.rectangle([0, 294, pair_img.shape[1], 320], fill=(140, 20, 20))
                txt = f"FAIL f{fi} ({fi/fps:.2f}s) {reason}: {'; '.join(res.get('flaws') or [])[:88]}"
                dr.text((6, 300), txt, fill=(255, 240, 120))
                sheet_rows.append(np.array(pil))
    finally:
        verifier.unload()

    if save_sheet_path is not None and sheet_rows:
        Image.fromarray(np.vstack(sheet_rows[:8])).save(save_sheet_path, quality=92)

    failed = [r for r in results if not r["pass"]]
    severe = [r for r in failed if r.get("severity") == "severe" or r.get("double_exposure") or r.get("anatomy_broken")]
    pass_rate = round(100.0 * (len(results) - len(failed)) / max(1, len(results)), 1)
    return {
        "vlm_repo": DEFAULT_VLM_REPO,
        "crops_inspected": len(results),
        "failed_count": len(failed),
        "severe_count": len(severe),
        "pass_rate_pct": pass_rate,
        "passed": len(severe) == 0 and pass_rate >= 90.0,
        "results": results,
    }


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--src_video", required=True)
    p.add_argument("--out_video", required=True)
    p.add_argument("--report_json", required=True)
    p.add_argument("--out_json", required=True)
    p.add_argument("--sheet_out", default="")
    args = p.parse_args()

    def _read_rgb(path: str) -> tuple[list[np.ndarray], float]:
        cap = cv2.VideoCapture(path)
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 25.0)
        fs = []
        while True:
            ok, b = cap.read()
            if not ok:
                break
            fs.append(cv2.cvtColor(b, cv2.COLOR_BGR2RGB))
        cap.release()
        return fs, fps

    src_f, _ = _read_rgb(args.src_video)
    out_f, fps = _read_rgb(args.out_video)
    meta = json.loads(Path(args.report_json).read_text(encoding="utf-8"))
    sheet_p = Path(args.sheet_out) if args.sheet_out else None
    summary = audit_video_with_vlm(src_f, out_f, meta, fps=fps, save_sheet_path=sheet_p)
    Path(args.out_json).write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(f"[VLM SUMMARY] passed={summary['passed']} pass_rate={summary['pass_rate_pct']}% failed={summary['failed_count']}/{summary['crops_inspected']} severe={summary['severe_count']}", flush=True)


if __name__ == "__main__":
    main()
