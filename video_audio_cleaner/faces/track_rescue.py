"""Pure-Python cast-prior track rescue for blurry/occluded face tracks."""
from __future__ import annotations


def rescue_cast_prior_tracks(
    tracks: list[dict],
    *,
    rescue_sim_min: float = 0.22,
    rescue_margin_min: float = 0.10,
    cast_confirm_sim: float = 0.35,
    min_face_w: float = 48.0,
) -> list[int]:
    """Rescue blurry/partially-occluded unmatched tracks that clearly belong to a confirmed clip person.

    A track that fell slightly below the global match threshold (e.g. due to motion blur or a veil)
    is rescued when:
      1. Its #1 candidate is already strongly confirmed elsewhere in the same clip,
      2. Its similarity >= rescue_sim_min and margin over #2 >= rescue_margin_min,
      3. Its face size >= min_face_w (skipping tiny distant background heads), and
      4. It does not overlap (>=5 frames) with another track already assigned to that same person.

    Returns the list of rescued track_ids (mutating ``tracks`` in place).
    """
    confirmed_pids = {
        tr["person_id"]
        for tr in tracks
        if tr.get("person_id") and float(tr.get("best_sim") or 0.0) >= cast_confirm_sim
    }
    if not confirmed_pids:
        return []

    # Process stronger candidates first so exclusivity always favors higher similarity
    candidates = [
        tr for tr in tracks
        if not tr.get("person_id")
        and tr.get("best_candidate_pid") in confirmed_pids
        and float(tr.get("best_sim") or 0.0) >= rescue_sim_min
        and float(tr.get("margin") or 0.0) >= rescue_margin_min
        and float(tr.get("median_face_w") or 0.0) >= min_face_w
    ]
    candidates.sort(key=lambda t: float(t.get("best_sim") or 0.0), reverse=True)

    rescued_ids: list[int] = []
    for tr in candidates:
        pid = tr["best_candidate_pid"]
        s0, e0 = int(tr["start_frame"]), int(tr["end_frame"])
        collides = False
        for other in tracks:
            if other is tr or other.get("person_id") != pid:
                continue
            overlap = min(e0, int(other["end_frame"])) - max(s0, int(other["start_frame"])) + 1
            if overlap >= 5:
                collides = True
                break
        if collides:
            continue
        tr["person_id"] = pid
        tr["rescued_cast_prior"] = True
        rescued_ids.append(int(tr["track_id"]))
    return rescued_ids
