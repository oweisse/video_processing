// Pure helpers for filtering, snapping, selecting, and stepping through detected scene cuts.
import type { SceneCut } from "./api";

export type SceneSensitivity = "fewer" | "normal" | "more";

export const SCENE_THRESHOLDS: Record<SceneSensitivity, number> = {
  fewer: 0.46,
  normal: 0.30,
  more: 0.18,
};

export function filterCuts(cuts: readonly SceneCut[] | undefined, sensitivity: SceneSensitivity): SceneCut[] {
  if (!cuts?.length) return [];
  const minScore = SCENE_THRESHOLDS[sensitivity];
  return cuts.filter((c) => c.score >= minScore);
}

/** Return the [start, end] scene bounds surrounding `t`, bounded by [0, duration]. */
export function sceneBoundsAt(t: number, cuts: readonly SceneCut[], duration: number): { start: number; end: number } {
  const dur = Math.max(0, duration);
  const clamped = Math.max(0, Math.min(dur, t));
  let start = 0;
  let end = dur;
  for (const c of cuts) {
    if (c.t <= clamped + 0.05) {
      if (c.t > start) start = c.t;
    } else if (c.t < end) {
      end = c.t;
      break;
    }
  }
  return { start: Math.max(0, start), end: Math.max(start, Math.min(dur, end)) };
}

/** Step from `t` to the previous (-1) or next (+1) scene cut, clamped to [0, duration]. */
export function adjacentSceneCut(t: number, cuts: readonly SceneCut[], dir: -1 | 1, duration: number): number {
  const dur = Math.max(0, duration);
  if (dir < 0) {
    // Allow a small back-step epsilon so pressing Prev right at a cut hops to the previous one
    const target = t - 0.35;
    for (let i = cuts.length - 1; i >= 0; i--) {
      if (cuts[i].t < target) return Math.max(0, cuts[i].t);
    }
    return 0;
  }
  const target = t + 0.25;
  for (let i = 0; i < cuts.length; i++) {
    if (cuts[i].t > target) return Math.min(dur, cuts[i].t);
  }
  return dur;
}

/** Softly snap `t` to the closest scene cut within `toleranceSec`; returns `{ t, snapped }`. */
export function snapToCut(t: number, cuts: readonly SceneCut[], toleranceSec: number): { t: number; snapped: boolean } {
  if (!cuts.length || toleranceSec <= 0) return { t, snapped: false };
  let bestT = t;
  let bestDist = toleranceSec;
  let snapped = false;
  for (const c of cuts) {
    const d = Math.abs(c.t - t);
    if (d <= bestDist) {
      bestDist = d;
      bestT = c.t;
      snapped = true;
    }
  }
  return { t: bestT, snapped };
}
