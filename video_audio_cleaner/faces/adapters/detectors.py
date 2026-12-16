"""ONNX face detection (SCRFD-10G) and 3D landmarks / pose / blink EAR (1k3d68)."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import cv2
import numpy as np
import onnxruntime as ort

from ..models import ensure_model


def _ort_providers() -> list[str]:
    avail = ort.get_available_providers()
    # CPU on M5 Pro is often faster and avoids CoreML dynamic-shape overhead for small ONNX models;
    # CoreML is used selectively where beneficial. Start with CPUExecutionProvider for rock-solid accuracy.
    return ["CPUExecutionProvider"] if "CPUExecutionProvider" in avail else avail


@dataclass
class Detection:
    bbox: np.ndarray      # [x1, y1, x2, y2]
    score: float
    kps: np.ndarray       # (5, 2)
    yaw: float = 0.0
    pitch: float = 0.0
    roll: float = 0.0
    ear: float = 0.30     # eye aspect ratio (blink metric)
    sharpness: float = 0.0

    @property
    def width(self) -> float:
        return float(self.bbox[2] - self.bbox[0])

    @property
    def height(self) -> float:
        return float(self.bbox[3] - self.bbox[1])


def _nms(dets: np.ndarray, iou_thresh: float) -> list[int]:
    x1, y1, x2, y2, scores = dets[:, 0], dets[:, 1], dets[:, 2], dets[:, 3], dets[:, 4]
    areas = (x2 - x1 + 1) * (y2 - y1 + 1)
    order = scores.argsort()[::-1]
    keep = []
    while order.size > 0:
        i = int(order[0])
        keep.append(i)
        xx1 = np.maximum(x1[i], x1[order[1:]])
        yy1 = np.maximum(y1[i], y1[order[1:]])
        xx2 = np.minimum(x2[i], x2[order[1:]])
        yy2 = np.minimum(y2[i], y2[order[1:]])
        w = np.maximum(0.0, xx2 - xx1 + 1)
        h = np.maximum(0.0, yy2 - yy1 + 1)
        inter = w * h
        ovr = inter / (areas[i] + areas[order[1:]] - inter + 1e-6)
        inds = np.where(ovr <= iou_thresh)[0]
        order = order[inds + 1]
    return keep


class SCRFDDetector:
    """InsightFace SCRFD-10G ONNX detector with exact multi-stride anchor decoding."""

    def __init__(self, model_path: Optional[Path] = None, det_size: tuple[int, int] = (640, 640)):
        path = model_path or ensure_model("scrfd_10g")
        opts = ort.SessionOptions()
        opts.log_severity_level = 3
        self.session = ort.InferenceSession(str(path), sess_options=opts, providers=_ort_providers())
        self.input_name = self.session.get_inputs()[0].name
        self.output_names = [o.name for o in self.session.get_outputs()]
        self.det_size = det_size
        self._feat_stride_fpn = [8, 16, 32]
        self._num_anchors = 2
        self._center_cache: dict[tuple[int, int, int], np.ndarray] = {}

    def detect(
        self,
        img_bgr_or_rgb: np.ndarray,
        *,
        is_rgb: bool = True,
        score_thresh: float = 0.35,
        nms_iou: float = 0.45,
        det_size: Optional[tuple[int, int]] = None,
    ) -> list[Detection]:
        img = img_bgr_or_rgb
        if img.dtype != np.uint8:
            img = (np.clip(img, 0, 1) * 255.0 + 0.5).astype(np.uint8)
        if not is_rgb:
            img = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
        in_w, in_h = det_size or self.det_size
        h, w = img.shape[:2]
        im_ratio = h / w
        model_ratio = in_h / in_w
        if im_ratio > model_ratio:
            new_h = in_h
            new_w = int(new_h / im_ratio)
        else:
            new_w = in_w
            new_h = int(new_w * im_ratio)
        det_scale = float(new_h) / h
        resized = cv2.resize(img, (new_w, new_h), interpolation=cv2.INTER_LINEAR)
        det_img = np.zeros((in_h, in_w, 3), dtype=np.uint8)
        det_img[:new_h, :new_w, :] = resized

        # SCRFD expects RGB normalized (img - 127.5) / 128.0 in NCHW
        blob = (det_img.astype(np.float32) - 127.5) / 128.0
        blob = np.transpose(blob, (2, 0, 1))[None, ...]
        outs = self.session.run(self.output_names, {self.input_name: blob})

        fmc = 3
        scores_list, bboxes_list, kpss_list = [], [], []
        for idx, stride in enumerate(self._feat_stride_fpn):
            scores = outs[idx].reshape(-1)
            bbox_preds = outs[idx + fmc].reshape(-1, 4) * stride
            kps_preds = outs[idx + fmc * 2].reshape(-1, 10) * stride
            fh, fw = in_h // stride, in_w // stride
            key = (fh, fw, stride)
            if key not in self._center_cache:
                ac = np.stack(np.mgrid[:fh, :fw][::-1], axis=-1).astype(np.float32)
                ac = (ac * stride).reshape((-1, 2))
                ac = np.stack([ac] * self._num_anchors, axis=1).reshape((-1, 2))
                self._center_cache[key] = ac
            centers = self._center_cache[key]
            pos = np.where(scores >= score_thresh)[0]
            if pos.size == 0:
                continue
            c = centers[pos]
            bp = bbox_preds[pos]
            x1 = c[:, 0] - bp[:, 0]
            y1 = c[:, 1] - bp[:, 1]
            x2 = c[:, 0] + bp[:, 2]
            y2 = c[:, 1] + bp[:, 3]
            bboxes = np.stack([x1, y1, x2, y2], axis=-1)
            kp = kps_preds[pos].reshape(-1, 5, 2)
            kpss = np.empty_like(kp)
            kpss[:, :, 0] = c[:, 0:1] + kp[:, :, 0]
            kpss[:, :, 1] = c[:, 1:2] + kp[:, :, 1]
            scores_list.append(scores[pos])
            bboxes_list.append(bboxes)
            kpss_list.append(kpss)

        if not scores_list:
            return []
        scores_all = np.concatenate(scores_list)
        bboxes_all = np.concatenate(bboxes_list, axis=0) / det_scale
        kpss_all = np.concatenate(kpss_list, axis=0) / det_scale
        pre = np.hstack([bboxes_all, scores_all[:, None]]).astype(np.float32)
        keep = _nms(pre, nms_iou)
        dets = []
        for k in keep:
            bb = np.clip(bboxes_all[k], [0, 0, 0, 0], [w, h, w, h]).astype(np.float32)
            kp = kpss_all[k].astype(np.float32)
            dets.append(Detection(bbox=bb, score=float(scores_all[k]), kps=kp))
        dets.sort(key=lambda d: d.score, reverse=True)
        return dets


class PoseLandmark3D:
    """InsightFace 1k3d68 ONNX model: 68 3D landmarks -> yaw, pitch, roll, and blink EAR."""

    def __init__(self, model_path: Optional[Path] = None):
        path = model_path or ensure_model("1k3d68")
        opts = ort.SessionOptions()
        opts.log_severity_level = 3
        self.session = ort.InferenceSession(str(path), sess_options=opts, providers=_ort_providers())
        self.input_name = self.session.get_inputs()[0].name
        self.output_name = self.session.get_outputs()[0].name
        self.input_size = 192

    def estimate(self, img_rgb: np.ndarray, bbox: np.ndarray) -> tuple[float, float, float, float]:
        """Return (yaw_deg, pitch_deg, roll_deg, ear)."""
        if img_rgb.dtype != np.uint8:
            img_rgb = (np.clip(img_rgb, 0, 1) * 255.0 + 0.5).astype(np.uint8)
        x1, y1, x2, y2 = [float(v) for v in bbox]
        bw, bh = x2 - x1, y2 - y1
        cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
        scale = self.input_size / (max(bw, bh) * 1.5 + 1e-6)
        M = np.array(
            [
                [scale, 0.0, self.input_size * 0.5 - cx * scale],
                [0.0, scale, self.input_size * 0.5 - cy * scale],
            ],
            dtype=np.float32,
        )
        crop = cv2.warpAffine(img_rgb, M, (self.input_size, self.input_size), borderValue=0)
        blob = np.transpose(crop.astype(np.float32), (2, 0, 1))[None, ...]
        pred = self.session.run([self.output_name], {self.input_name: blob})[0][0]
        pts = pred.reshape(-1, 3)
        # Convert from [-1, 1] normalized space to pixel space in crop
        pts[:, 0:2] = (pts[:, 0:2] + 1.0) * (self.input_size * 0.5)
        pts[:, 2] *= self.input_size * 0.5
        # Use standard 68-pt subset (last 68 points in 1k3d68 output are not always indexed directly;
        # fallback to solvePnP on 6 canonical landmarks or 2D/3D geometry)
        if pts.shape[0] == 68:
            lm68 = pts
        else:
            lm68 = pts[:68]
        # Compute pose via solvePnP on 6 canonical 68-pt landmarks (nose tip 30, chin 8, left eye 36, right eye 45, mouth 48, 54)
        idx = [30, 8, 36, 45, 48, 54]
        model_pts = np.array(
            [
                [0.0, 0.0, 0.0],
                [0.0, -330.0, -65.0],
                [-225.0, 170.0, -135.0],
                [225.0, 170.0, -135.0],
                [-150.0, -150.0, -125.0],
                [150.0, -150.0, -125.0],
            ],
            dtype=np.float64,
        )
        img_pts = lm68[idx, :2].astype(np.float64)
        f = float(self.input_size)
        cam = np.array([[f, 0, f / 2], [0, f, f / 2], [0, 0, 1]], dtype=np.float64)
        ok, rvec, _ = cv2.solvePnP(model_pts, img_pts, cam, np.zeros((4, 1)), flags=cv2.SOLVEPNP_EPNP)
        yaw = pitch = roll = 0.0
        if ok:
            rmat, _ = cv2.Rodrigues(rvec)
            angles, *_ = cv2.RQDecomp3x3(rmat)
            pitch, yaw, roll = float(angles[0]), float(angles[1]), float(angles[2])

        def _eye_ear(e: np.ndarray) -> float:
            v1 = np.linalg.norm(e[1] - e[5])
            v2 = np.linalg.norm(e[2] - e[4])
            h = np.linalg.norm(e[0] - e[3]) + 1e-6
            return float((v1 + v2) / (2.0 * h))

        ear = 0.5 * (_eye_ear(lm68[36:42, :2]) + _eye_ear(lm68[42:48, :2]))
        return yaw, pitch, roll, ear


def quick_yaw_from_kps5(kps5: np.ndarray) -> float:
    """Fast fallback yaw estimate in degrees from 5-pt eye-nose asymmetry."""
    le, re, nose = kps5[0], kps5[1], kps5[2]
    eye_mid = 0.5 * (le + re)
    iod = max(1.0, float(np.linalg.norm(re - le)))
    asym = float((nose[0] - eye_mid[0]) / (0.5 * iod))
    return float(np.clip(asym * 45.0, -80.0, 80.0))
