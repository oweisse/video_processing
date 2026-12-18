"""Identity embedders: glintr100 (grayscale-normalized matching) and w600k_r50 (swap vector)."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

import cv2
import numpy as np
import onnxruntime as ort

from ..models import ensure_model
from .crop_align import warp_face


def _to_luma_rgb(crop_rgb: np.ndarray) -> np.ndarray:
    """Replicate luminance across RGB channels so film/tape color casts never depress similarity.

    Adapted from /Users/ofir/git/colorize_pictures_v2/colorize/pipeline/faces.py.
    """
    if crop_rgb.dtype != np.uint8:
        crop_u8 = (np.clip(crop_rgb, 0, 1) * 255.0 + 0.5).astype(np.uint8)
    else:
        crop_u8 = crop_rgb
    gray = cv2.cvtColor(crop_u8, cv2.COLOR_RGB2GRAY) if crop_u8.ndim == 3 else crop_u8
    return np.repeat(gray[..., None], 3, axis=2)


class ArcFaceEmbedder:
    """ONNX ArcFace embedder (glintr100 or arcface_w600k_r50)."""

    def __init__(self, model_id: str = "glintr100", grayscale: bool = True, model_path: Optional[Path] = None):
        path = model_path or ensure_model(model_id)
        opts = ort.SessionOptions()
        opts.log_severity_level = 3
        opts.intra_op_num_threads = 4
        opts.inter_op_num_threads = 1
        self.session = ort.InferenceSession(str(path), sess_options=opts, providers=["CPUExecutionProvider"])
        self.input_name = self.session.get_inputs()[0].name
        self.output_name = self.session.get_outputs()[0].name
        self.grayscale = grayscale
        self.model_id = model_id

    def embed_crop112(self, crop112_rgb: np.ndarray) -> np.ndarray:
        """Embed an already-aligned 112x112 RGB crop -> L2-normalized float32 (512,)."""
        img = _to_luma_rgb(crop112_rgb) if self.grayscale else crop112_rgb
        if img.dtype != np.uint8:
            img = (np.clip(img, 0, 1) * 255.0 + 0.5).astype(np.uint8)
        if img.shape[:2] != (112, 112):
            img = cv2.resize(img, (112, 112), interpolation=cv2.INTER_AREA)
        blob = (img.astype(np.float32) - 127.5) / 127.5
        blob = np.transpose(blob, (2, 0, 1))[None, ...]
        emb = self.session.run([self.output_name], {self.input_name: blob})[0][0].astype(np.float32)
        norm = float(np.linalg.norm(emb))
        return emb / max(norm, 1e-8)

    def embed(self, img_rgb: np.ndarray, kps5: np.ndarray) -> np.ndarray:
        crop, _ = warp_face(img_rgb, kps5, "arcface_112")
        return self.embed_crop112(crop)
