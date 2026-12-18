"""Semantic face parsing (BiSeNet ResNet-34) and foreground occlusion masking (XSeg).

Implements `ParseNet AND NOT xseg_occluder` plus `eye_g` eyeglasses rim protection
(Carbon Plan §2.7).
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

import cv2
import numpy as np
import onnxruntime as ort

from ..models import ensure_model

# CelebAMask-HQ / BiSeNet 19-class indices:
# 0:bg, 1:skin, 2:l_brow, 3:r_brow, 4:l_eye, 5:r_eye, 6:eye_g (eyeglasses),
# 7:l_ear, 8:r_ear, 9:ear_r, 10:nose, 11:mouth, 12:u_lip, 13:l_lip,
# 14:neck, 15:neck_l, 16:cloth, 17:hair, 18:hat
INNER_FACE_CLASSES = (1, 2, 3, 4, 5, 10, 11, 12, 13)
MOUTH_CLASSES = (11, 12, 13)
EYEGLASSES_CLASS = 6


class FaceMasker:
    """BiSeNet semantic face parser + XSeg foreground occluder subtraction."""

    def __init__(self, bisenet_path: Optional[Path] = None, xseg_path: Optional[Path] = None):
        opts = ort.SessionOptions()
        opts.log_severity_level = 3
        opts.intra_op_num_threads = 4
        opts.inter_op_num_threads = 1
        self.bisenet = ort.InferenceSession(
            str(bisenet_path or ensure_model("bisenet_34")),
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )
        self.bisenet_in = self.bisenet.get_inputs()[0].name
        self.bisenet_out = self.bisenet.get_outputs()[0].name
        self.xseg = ort.InferenceSession(
            str(xseg_path or ensure_model("xseg_1")),
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )
        self.xseg_in = self.xseg.get_inputs()[0].name
        self.xseg_out = self.xseg.get_outputs()[0].name

    def parse_classes(self, crop512_rgb: np.ndarray) -> np.ndarray:
        """Run BiSeNet ResNet-34 on a 512x512 RGB crop -> uint8 class map (512, 512)."""
        img = crop512_rgb.astype(np.float32)
        if img.max() > 1.5:
            img = img / 255.0
        if img.shape[:2] != (512, 512):
            img = cv2.resize(img, (512, 512), interpolation=cv2.INTER_AREA)
        mean = np.array([0.485, 0.456, 0.406], dtype=np.float32)
        std = np.array([0.229, 0.224, 0.225], dtype=np.float32)
        blob = (img - mean) / std
        blob = np.transpose(blob, (2, 0, 1))[None, ...]
        logits = self.bisenet.run([self.bisenet_out], {self.bisenet_in: blob})[0][0]
        return logits.argmax(axis=0).astype(np.uint8)

    def xseg_mask(self, crop_rgb: np.ndarray) -> np.ndarray:
        """Run XSeg occluder model on an aligned face crop -> float32 (H, W) visible-face probability."""
        h, w = crop_rgb.shape[:2]
        img = crop_rgb.astype(np.float32)
        if img.max() > 1.5:
            img = img / 255.0
        # Inspect expected input layout (NHWC vs NCHW) and spatial size dynamically
        in_shape = self.xseg.get_inputs()[0].shape
        if len(in_shape) == 4 and in_shape[-1] == 3:
            sz = int(in_shape[1]) if isinstance(in_shape[1], int) else 256
            inp = cv2.resize(img, (sz, sz), interpolation=cv2.INTER_AREA)[None, ...]
        else:
            sz = int(in_shape[2]) if isinstance(in_shape[2], int) else 256
            inp = np.transpose(cv2.resize(img, (sz, sz), interpolation=cv2.INTER_AREA), (2, 0, 1))[None, ...]
        # XSeg expects BGR in [0, 1] (FaceFusion convention)
        if inp.shape[-1] == 3:
            inp = inp[..., ::-1].copy()
        else:
            inp = inp[:, ::-1, :, :].copy()
        out = self.xseg.run([self.xseg_out], {self.xseg_in: inp.astype(np.float32)})[0]
        m = np.squeeze(out).astype(np.float32)
        m = np.clip(m, 0.0, 1.0)
        if m.shape[:2] != (h, w):
            m = cv2.resize(m, (w, h), interpolation=cv2.INTER_LINEAR)
        return m

    def build_blend_mask(
        self,
        src_crop512_rgb: np.ndarray,
        *,
        erode_px: int = 2,
        feather_px: int = 14,
        mouth_keep_weight: float = 1.0,
    ) -> tuple[np.ndarray, dict]:
        """Compute eroded, feathered `ParseNet AND NOT xseg_occluder` mask + diagnostics.

        `mouth_keep_weight` in [0, 1]: 1.0 keeps restored mouth normally, 0.0 preserves
        base-video mouth/lip pixels using BiSeNet semantic lip classes `{11, 12, 13}`
        (with fallback ellipse if no mouth pixels are segmented).
        """
        cls = self.parse_classes(src_crop512_rgb)
        inner = np.isin(cls, INNER_FACE_CLASSES).astype(np.float32)
        glasses = (cls == EYEGLASSES_CLASS).astype(np.float32)
        xseg = self.xseg_mask(src_crop512_rgb)

        # Combine semantic face with XSeg visibility (soft intersection prevents hard holes)
        combined = inner * np.clip((xseg - 0.15) / 0.55, 0.0, 1.0)

        # Protect eyeglasses frames from being melted by restoration
        has_glasses = float(glasses.mean()) > 0.004
        if has_glasses:
            rim = cv2.dilate(glasses, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9)))
            rim_edge = np.clip(rim - cv2.erode(glasses, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))), 0, 1)
            combined = combined * (1.0 - 0.75 * rim_edge)

        # Semantic mouth attenuation (stable, track-level weight — never per-frame strobed)
        if mouth_keep_weight < 0.999:
            mouth_sem = np.isin(cls, MOUTH_CLASSES).astype(np.float32)
            if float(mouth_sem.sum()) >= 80.0:
                mouth_zone = cv2.dilate(mouth_sem, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (19, 19)))
            else:
                mouth_zone = np.zeros((512, 512), np.float32)
                cv2.ellipse(mouth_zone, (256, 372), (82, 42), 0, 0, 360, 1.0, -1)
            mouth_zone = cv2.GaussianBlur(mouth_zone, (0, 0), 14.0)
            combined = combined * (1.0 - (1.0 - mouth_keep_weight) * mouth_zone)

        if erode_px > 0:
            k = max(3, erode_px * 2 + 1)
            combined = cv2.erode(combined, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))
        if feather_px > 0:
            combined = cv2.GaussianBlur(combined, (0, 0), float(feather_px))

        # Keep mask strictly inside crop borders so paste-back never creates a box seam
        border = np.ones((512, 512), np.float32)
        border[:16, :] = 0.0
        border[-16:, :] = 0.0
        border[:, :16] = 0.0
        border[:, -16:] = 0.0
        border = cv2.GaussianBlur(border, (0, 0), 8.0)
        mask = np.clip(combined * border, 0.0, 1.0)
        vis_frac = float((combined > 0.3).sum()) / max(1.0, float((inner > 0.5).sum()))
        return mask, {"visible_fraction": round(vis_frac, 3), "has_glasses": has_glasses}
