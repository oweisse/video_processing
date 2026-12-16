"""Model weight discovery, reuse of local caches, and deterministic downloads.

Reuses weights already present in ~/.cache/huggingface, ~/.cache/colorize/models,
and repo weights/ before downloading anything new.
"""
from __future__ import annotations

import hashlib
import os
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

CACHE_ROOT = Path(os.environ.get("VAC_FACES_CACHE", Path.home() / ".cache" / "video-audio-cleaner" / "faces"))
MODELS_DIR = CACHE_ROOT / "models"
COLORIZE_MODELS = Path.home() / ".cache" / "colorize" / "models"
COLORIZE_PULID = Path(os.environ.get("COLORIZE_PULID", Path.home() / ".cache" / "colorize" / "pulid"))
REPO_WEIGHTS = Path(__file__).resolve().parents[2] / "weights"


@dataclass(frozen=True)
class ModelSpec:
    id: str
    filename: str
    hf_repo: Optional[str] = None
    hf_file: Optional[str] = None
    url: Optional[str] = None
    local_fallbacks: tuple[Path, ...] = ()
    description: str = ""


REGISTRY: dict[str, ModelSpec] = {
    # InsightFace antelopev2 (already cached in HF hub from colorize_pictures_v2 / PuLID)
    "scrfd_10g": ModelSpec(
        "scrfd_10g", "scrfd_10g_bnkps.onnx",
        hf_repo="DIAMONIK7777/antelopev2", hf_file="scrfd_10g_bnkps.onnx",
        description="SCRFD-10G face detector + 5-pt landmarks",
    ),
    "glintr100": ModelSpec(
        "glintr100", "glintr100.onnx",
        hf_repo="DIAMONIK7777/antelopev2", hf_file="glintr100.onnx",
        description="Glint360K ResNet-100 ArcFace identity embedder",
    ),
    "1k3d68": ModelSpec(
        "1k3d68", "1k3d68.onnx",
        hf_repo="DIAMONIK7777/antelopev2", hf_file="1k3d68.onnx",
        description="68-point 3D facial landmarks + yaw/pitch/roll",
    ),
    # FaceFusion ONNX models (swapper, swap embedder, face parser, occluder)
    "w600k_r50": ModelSpec(
        "w600k_r50", "arcface_w600k_r50.onnx",
        hf_repo="facefusion/models-3.0.0", hf_file="arcface_w600k_r50.onnx",
        description="WebFace600K ResNet-50 swap embedder (pinned for InSwapper/HyperSwap)",
    ),
    "inswapper_128": ModelSpec(
        "inswapper_128", "inswapper_128.onnx",
        hf_repo="facefusion/models-3.0.0", hf_file="inswapper_128.onnx",
        description="InSwapper 128x128 ONNX face swapper",
    ),
    "hyperswap_1b_256": ModelSpec(
        "hyperswap_1b_256", "hyperswap_1b_256.onnx",
        hf_repo="facefusion/models-3.3.0", hf_file="hyperswap_1b_256.onnx",
        description="HyperSwap 1b 256x256 ONNX face swapper",
    ),
    "bisenet_34": ModelSpec(
        "bisenet_34", "bisenet_resnet_34.onnx",
        hf_repo="facefusion/models-3.0.0", hf_file="bisenet_resnet_34.onnx",
        description="BiSeNet ResNet-34 19-class semantic face parser (incl. eyeglasses)",
    ),
    "xseg_1": ModelSpec(
        "xseg_1", "xseg_1.onnx",
        hf_repo="facefusion/models-3.1.0", hf_file="xseg_1.onnx",
        description="XSeg foreground face occluder segmentation",
    ),
    # PyTorch face enhancers (loaded cleanly via spandrel on MPS)
    "gfpgan_v14": ModelSpec(
        "gfpgan_v14", "GFPGANv1.4.pth",
        url="https://github.com/TencentARC/GFPGAN/releases/download/v1.3.0/GFPGANv1.4.pth",
        local_fallbacks=(REPO_WEIGHTS / "GFPGANv1.4.pth", COLORIZE_MODELS / "GFPGANv1.4.pth"),
        description="GFPGAN v1.4 face enhancer",
    ),
    "codeformer": ModelSpec(
        "codeformer", "codeformer.pth",
        url="https://github.com/sczhou/CodeFormer/releases/download/v0.1.0/codeformer.pth",
        local_fallbacks=(REPO_WEIGHTS / "codeformer.pth", COLORIZE_MODELS / "codeformer.pth"),
        description="CodeFormer face enhancer (fidelity-controllable)",
    ),
}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def ensure_model(model_id: str, download: bool = True) -> Path:
    """Resolve a model file from local fallbacks, HF cache, or download if missing."""
    spec = REGISTRY[model_id]
    for fb in spec.local_fallbacks:
        if fb.is_file() and fb.stat().st_size > 1024:
            return fb

    if spec.hf_repo and spec.hf_file:
        from huggingface_hub import hf_hub_download

        try:
            # Try local cache first so offline runs never touch the network.
            return Path(hf_hub_download(spec.hf_repo, spec.hf_file, local_files_only=True))
        except Exception:
            if not download:
                raise FileNotFoundError(f"Model {model_id} not cached locally ({spec.hf_repo}/{spec.hf_file})")
            return Path(hf_hub_download(spec.hf_repo, spec.hf_file))

    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    dst = MODELS_DIR / spec.filename
    if dst.is_file() and dst.stat().st_size > 1024:
        return dst
    if not download or not spec.url:
        raise FileNotFoundError(f"Model {model_id} not found at {dst}")
    tmp = dst.with_suffix(dst.suffix + ".part")
    urllib.request.urlretrieve(spec.url, tmp)
    os.replace(tmp, dst)
    return dst


def status_report() -> dict[str, dict]:
    out = {}
    for mid, spec in REGISTRY.items():
        try:
            p = ensure_model(mid, download=False)
            out[mid] = {"ready": True, "path": str(p), "size_mb": round(p.stat().st_size / 1e6, 1)}
        except Exception as exc:
            out[mid] = {"ready": False, "error": str(exc)}
    return out
