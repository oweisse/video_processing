"""PyTorch MPS face enhancers (CodeFormer & GFPGAN v1.4 via spandrel) + crop pre-conditioning.

Pre-conditioning helpers (`clean_lines`, `clean_lower_face`, `mouth_evidence`) adapted
directly from /Users/ofir/git/colorize_pictures_v2/colorize/pipeline/face_detail.py and faceref.py.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

import cv2
import numpy as np
import torch

from ..models import ensure_model

# Template rows/cols around the lips in FFHQ 512 space (from colorize_pictures_v2/face_detail.py)
MOUTH_BOX = (340, 405, 205, 310)
MOUTH_NONE = 1.10
MOUTH_SURE = 1.30


def _lower_face_mask() -> np.ndarray:
    """Feathered mask below the eyes (y >= 295 in 512 FFHQ space) so eyes/brows stay untouched."""
    yy = np.arange(512, dtype=np.float32)[:, None]
    ramp = np.clip((yy - 295.0) / 25.0, 0.0, 1.0) * np.ones((1, 512), np.float32)
    face = np.zeros((512, 512), np.float32)
    cv2.ellipse(face, (256, 300), (175, 230), 0, 0, 360, 1.0, -1)
    return cv2.GaussianBlur(ramp * face, (0, 0), 6)[..., None]


_LOWER_FACE = _lower_face_mask()


def clean_lower_face(crop512_rgb: np.ndarray) -> np.ndarray:
    """Denoise film/tape grain below the eyes so CodeFormer/GFPGAN don't hallucinate stubble."""
    c = crop512_rgb.astype(np.float32)
    if c.max() > 1.5:
        c = c / 255.0
    c8 = (np.clip(c, 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8)
    den = cv2.fastNlMeansDenoisingColored(c8, None, 10, 10, 7, 21).astype(np.float32) / 255.0
    return np.clip(c * (1.0 - _LOWER_FACE) + den * _LOWER_FACE, 0.0, 1.0).astype(np.float32)


def mouth_evidence(crop512_rgb: np.ndarray) -> float:
    """Horizontal-to-vertical Sobel edge energy ratio around the lips (gy^2 / gx^2).

    A real visible mouth line scores > 1.2; blur, noise, or a thick beard scores ~1.0.
    """
    c = crop512_rgb.astype(np.float32)
    if c.max() > 1.5:
        c = c / 255.0
    g = cv2.GaussianBlur(c.mean(axis=2), (0, 0), 2.0)
    y0, y1, x0, x1 = MOUTH_BOX
    gy = cv2.Sobel(g, cv2.CV_32F, 0, 1)[y0:y1, x0:x1]
    gx = cv2.Sobel(g, cv2.CV_32F, 1, 0)[y0:y1, x0:x1]
    floor = gx.size * 1e-6
    return float((gy ** 2).sum() / ((gx ** 2).sum() + floor))


def mouth_keep_weight(crop512_rgb: np.ndarray) -> float:
    """Ramp in [0, 1] indicating how strongly to allow restored mouth pixels."""
    ev = mouth_evidence(crop512_rgb)
    return float(np.clip((ev - MOUTH_NONE) / (MOUTH_SURE - MOUTH_NONE), 0.0, 1.0))


def clean_lines(crop512_rgb: np.ndarray) -> tuple[np.ndarray, int]:
    """Remove thin bright or dark emulsion scratches inside the face crop without erasing highlights."""
    c = crop512_rgb.astype(np.float32)
    if c.max() > 1.5:
        c = c / 255.0
    g = cv2.cvtColor(c, cv2.COLOR_RGB2GRAY) * 255.0
    se = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11))
    top_hat = g - cv2.morphologyEx(g, cv2.MORPH_OPEN, se)
    black_hat = cv2.morphologyEx(g, cv2.MORPH_CLOSE, se) - g
    resp = np.maximum(top_hat, black_hat)
    seeds = (resp > 30.0).astype(np.uint8)
    n, lab, st, _ = cv2.connectedComponentsWithStats(seeds, 8)
    lines = np.zeros(g.shape, np.uint8)
    for i in range(1, n):
        w, h = st[i, cv2.CC_STAT_WIDTH], st[i, cv2.CC_STAT_HEIGHT]
        if max(w, h) >= 12 and st[i, cv2.CC_STAT_AREA] <= 0.45 * w * h:
            lines[lab == i] = 1
    if not lines.any():
        return c, 0
    m = cv2.dilate(lines, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)))
    c8 = (np.clip(c, 0, 1) * 255.0 + 0.5).astype(np.uint8)
    filled = cv2.inpaint(c8, m * 255, 3, cv2.INPAINT_TELEA).astype(np.float32) / 255.0
    return filled, int(m.sum())


class FaceEnhancer:
    """CodeFormer or GFPGAN v1.4 loaded via spandrel on MPS/CPU."""

    def __init__(self, model_id: str = "codeformer", model_path: Optional[Path] = None):
        if model_id not in ("codeformer", "gfpgan_v14"):
            raise ValueError(f"Unsupported enhancer: {model_id}")
        self.model_id = model_id
        self.path = model_path or ensure_model(model_id)
        self._model = None
        self._device = "mps" if torch.backends.mps.is_available() else "cpu"

    def load(self) -> None:
        if self._model is not None:
            return
        import spandrel
        import spandrel_extra_arches

        spandrel_extra_arches.install(ignore_duplicates=True)
        desc = spandrel.ModelLoader().load_from_file(str(self.path))
        desc.to(self._device)
        desc.eval()
        self._model = desc

    def enhance(self, crop512_rgb: np.ndarray, fidelity: float = 0.82) -> np.ndarray:
        """Enhance a 512x512 float32 RGB [0, 1] aligned face crop."""
        self.load()
        c = crop512_rgb.astype(np.float32)
        if c.max() > 1.5:
            c = c / 255.0
        if c.shape[:2] != (512, 512):
            c = cv2.resize(c, (512, 512), interpolation=cv2.INTER_CUBIC)
        x = torch.from_numpy(np.ascontiguousarray(c.transpose(2, 0, 1)))[None].float().to(self._device)
        with torch.no_grad():
            if self.model_id == "codeformer":
                # spandrel CodeFormer expects [-1, 1] or [0, 1]? Check descriptor input_channels / call:
                # spandrel wraps normalization automatically via ImageModelDescriptor.__call__,
                # and underlying CodeFormer accepts weight=fidelity in model.model(x, w=fidelity).
                y = self._model.model((x - 0.5) * 2.0, weight=float(fidelity), adain=True)
                if isinstance(y, tuple):
                    y = y[0]
                y = (y.clamp(-1, 1) + 1.0) * 0.5
            else:
                y = self._model(x).clamp(0, 1)
        return y[0].permute(1, 2, 0).cpu().numpy().astype(np.float32)
