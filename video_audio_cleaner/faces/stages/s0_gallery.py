"""Stage 0: Unlabeled high-res stills gallery indexing & transitive cannot-link clustering.

Implements Carbon Plan §2.2:
- EXIF orientation + automatic 90/180/270 deg retry for scanned prints with 0 detections.
- Dual embeddings: glintr100 (grayscale-normalized match) + arcface_w600k_r50 (swap).
- 1k3d68 3D pose (yaw/pitch/roll) + grain-stripped canonical sharpness.
- Greedy agglomerative clustering with hard transitive same-photo cannot-link.
- Surfacing of `maybe_same` pairs (>= 0.35), intra-cluster outliers (< 0.50 to medoid),
  and intra-gallery similarity calibration stats.
- Explicit photo-attribution metadata so the user can verify "Taking faces of X from photos A, B, C...".
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import cv2
import numpy as np
from PIL import Image, ImageOps

from ..adapters.crop_align import canonical_sharpness, warp_face
from ..adapters.detectors import PoseLandmark3D, SCRFDDetector, quick_yaw_from_kps5
from ..adapters.embedders import ArcFaceEmbedder

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".heic", ".tif", ".tiff", ".webp"}


def list_still_images(stills_dir: Path) -> list[Path]:
    stills_dir = Path(stills_dir).expanduser().resolve()
    files = []
    for p in sorted(stills_dir.rglob("*")):
        if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in IMAGE_EXTENSIONS:
            files.append(p)
    return files


def stills_fingerprint(stills_dir: Path) -> str:
    stills_dir = Path(stills_dir).expanduser().resolve()
    h = hashlib.sha256()
    for p in list_still_images(stills_dir):
        st = p.stat()
        h.update(f"{p.relative_to(stills_dir)}|{st.st_size}|{int(st.st_mtime)}\n".encode("utf-8"))
    return h.hexdigest()[:12]


def load_still_rgb(path: Path) -> np.ndarray:
    """Load still image honoring EXIF orientation, returned as uint8 RGB."""
    with Image.open(path) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        return np.array(im, dtype=np.uint8)


def _rotate_rgb(img: np.ndarray, deg: int) -> np.ndarray:
    if deg == 90:
        return cv2.rotate(img, cv2.ROTATE_90_CLOCKWISE)
    if deg == 180:
        return cv2.rotate(img, cv2.ROTATE_180)
    if deg == 270:
        return cv2.rotate(img, cv2.ROTATE_90_COUNTERCLOCKWISE)
    return img


@dataclass
class StillFace:
    face_id: str
    photo_id: str
    photo_path: str
    filename: str
    rotation_deg: int
    bbox: list[float]
    kps: list[list[float]]
    det_score: float
    face_w: float
    yaw: float
    pitch: float
    roll: float
    sharpness: float
    thumb_path: str
    match_emb: np.ndarray   # (512,) glintr100 grayscale
    swap_emb: np.ndarray    # (512,) w600k_r50 RGB


def cluster_faces_cannot_link(
    faces: list[StillFace],
    *,
    link_min: float = 0.45,
    maybe_same_min: float = 0.35,
    outlier_medoid_min: float = 0.50,
) -> tuple[list[list[int]], list[dict], dict[int, list[int]]]:
    """Greedy average-linkage agglomerative clustering with transitive same-photo cannot-link.

    Returns (clusters_as_face_indices, maybe_same_pairs, cluster_idx_to_outlier_face_indices).
    """
    n = len(faces)
    if n == 0:
        return [], [], {}

    M = np.stack([f.match_emb for f in faces], axis=0)
    sim_mat = np.clip(M @ M.T, -1.0, 1.0)

    clusters: list[list[int]] = [[i] for i in range(n)]
    photo_sets: list[set[str]] = [{faces[i].photo_id} for i in range(n)]

    while len(clusters) > 1:
        best_pair: Optional[tuple[int, int]] = None
        best_sim = -1.0
        k = len(clusters)
        for u in range(k):
            pu = photo_sets[u]
            cu = clusters[u]
            for v in range(u + 1, k):
                if pu & photo_sets[v]:
                    continue  # hard transitive cannot-link: never merge two faces from same photo
                s = float(sim_mat[np.ix_(cu, clusters[v])].mean())
                if s > best_sim:
                    best_sim = s
                    best_pair = (u, v)
        if best_pair is None or best_sim < link_min:
            break
        u, v = best_pair
        clusters[u] = clusters[u] + clusters[v]
        photo_sets[u] = photo_sets[u] | photo_sets[v]
        del clusters[v]
        del photo_sets[v]

    # Sort clusters largest-first, then highest quality
    clusters.sort(key=lambda idxs: (-len(idxs), -max(faces[i].sharpness for i in idxs)))

    # Surface maybe_same pairs (including photo-collision-blocked high-sim pairs)
    maybe_same = []
    for u in range(len(clusters)):
        for v in range(u + 1, len(clusters)):
            s = float(sim_mat[np.ix_(clusters[u], clusters[v])].mean())
            if s >= maybe_same_min:
                shared = sorted({faces[i].filename for i in clusters[u]} & {faces[i].filename for i in clusters[v]})
                maybe_same.append(
                    {
                        "person_a": f"person_{u + 1:02d}",
                        "person_b": f"person_{v + 1:02d}",
                        "mean_sim": round(s, 4),
                        "blocked_by_shared_photos": shared,
                    }
                )
    maybe_same.sort(key=lambda x: -x["mean_sim"])

    # Flag intra-cluster outliers vs cluster medoid
    outliers: dict[int, list[int]] = {}
    for ci, idxs in enumerate(clusters):
        if len(idxs) < 3:
            continue
        sub = sim_mat[np.ix_(idxs, idxs)]
        medoid_local = int(np.argmax(sub.mean(axis=1)))
        bad = [idxs[j] for j in range(len(idxs)) if j != medoid_local and float(sub[j, medoid_local]) < outlier_medoid_min]
        if bad:
            outliers[ci] = bad

    return clusters, maybe_same, outliers


def build_gallery(
    stills_dir: Path,
    out_dir: Path,
    *,
    min_still_face_px: int = 60,
    score_thresh: float = 0.50,
    link_min: float = 0.45,
    maybe_same_min: float = 0.35,
    max_photos: Optional[int] = None,
    force: bool = False,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
) -> dict:
    """Index all photos in `stills_dir`, cluster people, save gallery.json + embeddings.npz."""
    stills_dir = Path(stills_dir).expanduser().resolve()
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    thumbs_dir = out_dir / "thumbs"
    thumbs_dir.mkdir(exist_ok=True)

    fp = stills_fingerprint(stills_dir)
    gallery_json = out_dir / "gallery.json"
    emb_npz = out_dir / "embeddings.npz"
    if not force and gallery_json.exists() and emb_npz.exists():
        cached = json.loads(gallery_json.read_text(encoding="utf-8"))
        if cached.get("fingerprint") == fp:
            if progress_cb is not None:
                n_cached = int(cached.get("photos_scanned") or 1)
                progress_cb(n_cached, n_cached, f"Using cached gallery ({n_cached} photos)")
            return cached

    if progress_cb is not None:
        progress_cb(0, 1, "Loading photo indexing models")
    detector = SCRFDDetector(det_size=(640, 640))
    pose3d = PoseLandmark3D()
    match_emb_model = ArcFaceEmbedder("glintr100", grayscale=True)
    swap_emb_model = ArcFaceEmbedder("w600k_r50", grayscale=False)

    photos = list_still_images(stills_dir)
    if max_photos is not None:
        photos = photos[:max_photos]

    faces: list[StillFace] = []
    photo_records = []

    for pi, photo_path in enumerate(photos):
        try:
            rgb0 = load_still_rgb(photo_path)
        except Exception as exc:
            photo_records.append({"filename": photo_path.name, "error": str(exc), "faces": 0})
            continue

        chosen_deg = 0
        rgb = rgb0
        dets = detector.detect(rgb, is_rgb=True, score_thresh=score_thresh)
        if not dets:
            for deg in (90, 270, 180):
                rot = _rotate_rgb(rgb0, deg)
                cand = detector.detect(rot, is_rgb=True, score_thresh=score_thresh)
                if cand:
                    chosen_deg = deg
                    rgb = rot
                    dets = cand
                    break

        kept = 0
        photo_id = f"p{pi:04d}"
        photo_faces: list[StillFace] = []
        for fi, d in enumerate(dets):
            fw = max(d.width, d.height)
            if fw < min_still_face_px:
                continue
            try:
                yaw, pitch, roll, _ = pose3d.estimate(rgb, d.bbox)
            except Exception:
                yaw, pitch, roll = quick_yaw_from_kps5(d.kps), 0.0, 0.0
            sharp = canonical_sharpness(rgb, d.kps)
            m_vec = match_emb_model.embed(rgb, d.kps)
            s_vec = swap_emb_model.embed(rgb, d.kps)
            face_id = f"{photo_id}_f{fi}"
            crop256, _ = warp_face(rgb, d.kps, "ffhq_256")
            thumb_file = thumbs_dir / f"{face_id}.jpg"
            cv2.imwrite(str(thumb_file), cv2.cvtColor(crop256, cv2.COLOR_RGB2BGR), [int(cv2.IMWRITE_JPEG_QUALITY), 90])

            photo_faces.append(
                StillFace(
                    face_id=face_id,
                    photo_id=photo_id,
                    photo_path=str(photo_path),
                    filename=photo_path.name,
                    rotation_deg=chosen_deg,
                    bbox=[round(float(x), 1) for x in d.bbox],
                    kps=[[round(float(x), 1), round(float(y), 1)] for x, y in d.kps],
                    det_score=round(d.score, 4),
                    face_w=round(fw, 1),
                    yaw=round(yaw, 1),
                    pitch=round(pitch, 1),
                    roll=round(roll, 1),
                    sharpness=round(sharp, 1),
                    thumb_path=str(thumb_file),
                    match_emb=m_vec,
                    swap_emb=s_vec,
                )
            )
        # Deduplicate prism / multi-exposure / album-collage repeats of the exact same person
        # inside one image file (cosine >= 0.72): keep the sharpest instance so cannot-link
        # does not fracture one person into multiple clusters.
        photo_faces.sort(key=lambda sf: -(sf.sharpness * sf.det_score))
        deduped: list[StillFace] = []
        for sf in photo_faces:
            if any(float(np.dot(sf.match_emb, prev.match_emb)) >= 0.72 for prev in deduped):
                continue
            deduped.append(sf)
        faces.extend(deduped)
        kept = len(deduped)
        photo_records.append(
            {
                "photo_id": photo_id,
                "filename": photo_path.name,
                "path": str(photo_path),
                "rotation_deg": chosen_deg,
                "faces": kept,
            }
        )
        if progress_cb is not None:
            progress_cb(pi + 1, max(1, len(photos)), f"Indexed photo {pi + 1}/{len(photos)} ({len(faces)} faces)")

    if progress_cb is not None:
        progress_cb(len(photos), max(1, len(photos)), f"Clustering {len(faces)} faces into people")
    clusters, maybe_same, outliers = cluster_faces_cannot_link(
        faces,
        link_min=link_min,
        maybe_same_min=maybe_same_min,
    )

    # Build per-person prototypes & intra-gallery calibration stats
    people = []
    match_vecs = {}
    swap_vecs = {}
    all_match_embs = np.stack([f.match_emb for f in faces], axis=0) if faces else np.zeros((0, 512), np.float32)
    all_swap_embs = np.stack([f.swap_emb for f in faces], axis=0) if faces else np.zeros((0, 512), np.float32)

    for ci, idxs in enumerate(clusters):
        pid = f"person_{ci + 1:02d}"
        outlier_set = set(outliers.get(ci, []))
        # Quality-weighted prototype (frontal + sharp stills carry more weight; exclude flagged outliers)
        good_idxs = [i for i in idxs if i not in outlier_set] or idxs
        weights = np.array(
            [
                max(0.1, float(np.cos(np.radians(min(75.0, abs(faces[i].yaw))))))
                * (1.0 + np.log1p(max(0.0, faces[i].sharpness)))
                for i in good_idxs
            ],
            dtype=np.float32,
        )
        weights /= max(float(weights.sum()), 1e-8)
        m_proto = (all_match_embs[good_idxs] * weights[:, None]).sum(axis=0)
        m_proto /= max(float(np.linalg.norm(m_proto)), 1e-8)
        s_proto = (all_swap_embs[good_idxs] * weights[:, None]).sum(axis=0)
        s_proto /= max(float(np.linalg.norm(s_proto)), 1e-8)
        match_vecs[pid] = m_proto.astype(np.float32)
        swap_vecs[pid] = s_proto.astype(np.float32)

        # Intra-cluster leave-one-out similarity stats (anchors L=95 in Likeness Score)
        if len(good_idxs) >= 2:
            sub = all_match_embs[good_idxs] @ all_match_embs[good_idxs].T
            tri = sub[np.triu_indices(len(good_idxs), k=1)]
            intra_mean = float(tri.mean())
            intra_min = float(tri.min())
        else:
            intra_mean = None
            intra_min = None

        # Sort faces in person by quality descending (best frontal sharp still first)
        ordered = sorted(
            idxs,
            key=lambda i: -(
                max(0.1, float(np.cos(np.radians(min(75.0, abs(faces[i].yaw)))))) * faces[i].sharpness
            ),
        )
        people.append(
            {
                "person_id": pid,
                "display_name": pid,
                "num_photos": len(idxs),
                "intra_sim_mean": round(intra_mean, 4) if intra_mean is not None else None,
                "intra_sim_min": round(intra_min, 4) if intra_min is not None else None,
                "outlier_face_ids": [faces[i].face_id for i in outliers.get(ci, [])],
                "faces": [
                    {
                        "face_index": i,
                        "face_id": faces[i].face_id,
                        "filename": faces[i].filename,
                        "photo_path": faces[i].photo_path,
                        "rotation_deg": faces[i].rotation_deg,
                        "bbox": faces[i].bbox,
                        "face_w": faces[i].face_w,
                        "yaw": faces[i].yaw,
                        "pitch": faces[i].pitch,
                        "sharpness": faces[i].sharpness,
                        "thumb_path": faces[i].thumb_path,
                        "outlier": i in outlier_set,
                    }
                    for i in ordered
                ],
            }
        )

    # Nearest other person cosine similarity for each person
    for p in people:
        pid = p["person_id"]
        others = [float(np.dot(match_vecs[pid], match_vecs[q["person_id"]])) for q in people if q["person_id"] != pid]
        p["nearest_other_person_sim"] = round(max(others), 4) if others else None

    np.savez_compressed(
        emb_npz,
        face_ids=np.array([f.face_id for f in faces]),
        match_embs=all_match_embs,
        swap_embs=all_swap_embs,
        **{f"match_{pid}": v for pid, v in match_vecs.items()},
        **{f"swap_{pid}": v for pid, v in swap_vecs.items()},
    )

    gallery = {
        "stills_dir": str(stills_dir),
        "fingerprint": fp,
        "photos_scanned": len(photos),
        "faces_detected": len(faces),
        "people_count": len(people),
        "people": people,
        "maybe_same": maybe_same,
        "photos": photo_records,
    }
    gallery_json.write_text(json.dumps(gallery, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return gallery
