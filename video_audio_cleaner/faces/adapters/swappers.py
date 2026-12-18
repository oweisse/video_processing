"""ONNX face swappers: HyperSwap-1b-256 and InSwapper-128."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

import cv2
import numpy as np
import onnx
import onnxruntime as ort
from onnx import numpy_helper

from ..models import ensure_model
from .crop_align import warp_face


def _load_emap(model_path: Path) -> Optional[np.ndarray]:
    """Extract the 512x512 latent projection matrix (emap) embedded in inswapper_128.onnx."""
    graph = onnx.load(str(model_path)).graph
    for init in reversed(graph.initializer):
        arr = numpy_helper.to_array(init)
        if arr.shape == (512, 512):
            return arr.astype(np.float32)
    return None


class FaceSwapper:
    """Unified adapter for `inswapper_128` (128x128) and `hyperswap_1b_256` (256x256)."""

    def __init__(self, model_id: str = "hyperswap_1b_256", model_path: Optional[Path] = None):
        if model_id not in ("inswapper_128", "hyperswap_1b_256"):
            raise ValueError(f"Unsupported swapper: {model_id}")
        self.model_id = model_id
        self.path = model_path or ensure_model(model_id)
        opts = ort.SessionOptions()
        opts.log_severity_level = 3
        opts.intra_op_num_threads = 4
        opts.inter_op_num_threads = 1
        self.session = ort.InferenceSession(str(self.path), sess_options=opts, providers=["CPUExecutionProvider"])
        self.inputs = self.session.get_inputs()
        self.output_name = self.session.get_outputs()[0].name
        self.size = 256 if model_id == "hyperswap_1b_256" else 128
        self.template = "arcface_256" if self.size == 256 else "arcface_128"
        self.emap = _load_emap(self.path) if model_id == "inswapper_128" else None

        # Identify which ONNX input is target image (4D) vs source embedding (2D)
        self.target_name = next(i.name for i in self.inputs if len(i.shape) == 4)
        self.source_name = next(i.name for i in self.inputs if len(i.shape) == 2)

    def prepare_source_embedding(self, w600k_embedding: np.ndarray) -> np.ndarray:
        """Project L2-normalized w600k_r50 embedding into swapper's latent space."""
        e = np.asarray(w600k_embedding, dtype=np.float32).reshape(1, 512)
        e = e / max(float(np.linalg.norm(e)), 1e-8)
        if self.emap is not None:
            latent = e @ self.emap
            latent = latent / max(float(np.linalg.norm(latent)), 1e-8)
            return latent.astype(np.float32)
        return e.astype(np.float32)

    def swap_crop(self, target_crop_rgb: np.ndarray, source_latent: np.ndarray) -> np.ndarray:
        """Run swapper on an already aligned RGB crop (float32 0..1 or uint8) -> float32 RGB 0..1."""
        img = target_crop_rgb.astype(np.float32)
        if img.max() > 1.5:
            img = img / 255.0
        if img.shape[:2] != (self.size, self.size):
            img = cv2.resize(img, (self.size, self.size), interpolation=cv2.INTER_AREA)

        if self.model_id == "hyperswap_1b_256":
            # FaceFusion HyperSwap normalization: RGB in [-1, 1]
            blob = (img - 0.5) / 0.5
        else:
            # InSwapper normalization: RGB in [0, 1]
            blob = img
        blob = np.transpose(blob, (2, 0, 1))[None, ...].astype(np.float32)
        out = self.session.run(
            [self.output_name],
            {self.target_name: blob, self.source_name: source_latent},
        )[0][0]
        out = np.transpose(out, (1, 2, 0))
        if self.model_id == "hyperswap_1b_256":
            out = (out + 1.0) * 0.5
        return np.clip(out, 0.0, 1.0).astype(np.float32)

    def swap_in_frame(self, frame_rgb: np.ndarray, kps5: np.ndarray, source_latent: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Warp face to swapper space, swap, and return (swapped_crop_rgb, M)."""
        crop, M = warp_face(frame_rgb, kps5, self.template)
        swapped = self.swap_crop(crop, source_latent)
        return swapped, M
