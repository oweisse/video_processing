"""Calibrated 0-100% Face Likeness Score and Safety Gate (Carbon Plan §3).

All embeddings are L2-normalized glintr100 vectors computed on grayscale-normalized crops
so film/tape color casts or B&W-vs-color still differences never depress scores.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional

import numpy as np

TIERS = (
    (85, "High Likeness", "#2e6f40"),
    (70, "Good Likeness", "#4d7c5a"),
    (50, "Borderline", "#c98a2c"),
    (0, "Rejected (Film Kept)", "#af593e"),
)


def tier_for(score: int) -> tuple[str, str]:
    for lo, label, color in TIERS:
        if score >= lo:
            return label, color
    return TIERS[-1][1], TIERS[-1][2]


def still_parity_ceiling(intra_sim_mean: Optional[float]) -> float:
    """Anchor L=95 to the person's own still-photo cluster spread, clipped to [0.62, 0.78]."""
    if intra_sim_mean is None or not np.isfinite(intra_sim_mean):
        return 0.70
    return float(np.clip(intra_sim_mean, 0.62, 0.78))


def calibrate_score(
    s_eff: float,
    margin_imp: float,
    *,
    s_floor: float = 0.35,
    s_ceil: float = 0.70,
    min_margin: float = 0.02,
) -> tuple[int, bool]:
    """Map effective cosine similarity + impostor margin -> (score_0_100, accepted)."""
    if s_eff < s_floor or margin_imp <= min_margin:
        raw = 50.0 * max(0.0, s_eff) / max(s_floor, 1e-6)
        return int(min(49, round(raw))), False
    if s_eff <= s_ceil:
        val = 50.0 + 45.0 * (s_eff - s_floor) / max(s_ceil - s_floor, 1e-6)
        return int(round(val)), True
    val = 95.0 + 5.0 * (s_eff - s_ceil) / max(1.0 - s_ceil, 1e-6)
    return int(min(100, round(val))), True


@dataclass
class FrameLikeness:
    likeness: int
    tier: str
    accepted: bool
    s_eff: float
    s_mean: float
    s_pose: float
    s_scan: float
    s_orig: float
    delta_gain: float
    margin_imp: float
    closest_still_file: Optional[str] = None
    closest_still_yaw: Optional[float] = None

    def as_dict(self) -> dict:
        return {
            "likeness": self.likeness,
            "tier": self.tier,
            "accepted": self.accepted,
            "s_eff": round(self.s_eff, 4),
            "s_mean": round(self.s_mean, 4),
            "s_pose": round(self.s_pose, 4),
            "s_scan": round(self.s_scan, 4),
            "s_orig": round(self.s_orig, 4),
            "delta_gain": round(self.delta_gain, 4),
            "margin_imp": round(self.margin_imp, 4),
            "closest_still_file": self.closest_still_file,
            "closest_still_yaw": round(self.closest_still_yaw, 1) if self.closest_still_yaw is not None else None,
        }


def score_frame(
    e_rest: np.ndarray,
    e_orig: np.ndarray,
    person_match_vec: np.ndarray,
    person_stills: Iterable[tuple[np.ndarray, float, str]],
    other_match_vecs: Iterable[np.ndarray],
    *,
    frame_yaw: float = 0.0,
    intra_sim_mean: Optional[float] = None,
    s_floor: float = 0.35,
) -> FrameLikeness:
    """Compute all Carbon Plan §3.1/§3.2 likeness metrics for one restored crop."""
    e_rest = np.asarray(e_rest, dtype=np.float32)
    e_orig = np.asarray(e_orig, dtype=np.float32)
    m_p = np.asarray(person_match_vec, dtype=np.float32)

    s_mean = float(np.dot(e_rest, m_p))
    s_orig = float(np.dot(e_orig, m_p))
    s_scan = float(np.dot(e_rest, e_orig))

    stills_list = list(person_stills)
    if stills_list:
        best_still = min(stills_list, key=lambda item: abs(frame_yaw - item[1]))
        s_pose = float(np.dot(e_rest, best_still[0]))
        closest_file = best_still[2]
        closest_yaw = float(best_still[1])
    else:
        s_pose = s_mean
        closest_file = None
        closest_yaw = None

    s_eff = max(s_mean, 0.5 * s_mean + 0.5 * s_pose)
    others = list(other_match_vecs)
    max_other = max((float(np.dot(e_rest, q)) for q in others), default=-1.0)
    margin_imp = s_mean - max_other if others else 1.0
    delta_gain = s_eff - s_orig

    s_ceil = still_parity_ceiling(intra_sim_mean)
    score, accepted = calibrate_score(s_eff, margin_imp, s_floor=s_floor, s_ceil=s_ceil)
    tier, _ = tier_for(score)
    return FrameLikeness(
        likeness=score,
        tier=tier,
        accepted=accepted,
        s_eff=s_eff,
        s_mean=s_mean,
        s_pose=s_pose,
        s_scan=s_scan,
        s_orig=s_orig,
        delta_gain=delta_gain,
        margin_imp=margin_imp,
        closest_still_file=closest_file,
        closest_still_yaw=closest_yaw,
    )
