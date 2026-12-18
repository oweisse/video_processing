import { describe, expect, it } from "vitest";
import { adjacentSceneCut, filterCuts, sceneBoundsAt, snapToCut } from "./scenes";

const CUTS = [
  { t: 10.0, score: 0.72 },
  { t: 25.5, score: 0.35 },
  { t: 40.0, score: 0.22 },
  { t: 55.0, score: 0.58 },
];

describe("scenes helpers", () => {
  it("filters cuts by sensitivity preset", () => {
    expect(filterCuts(CUTS, "fewer").map((c) => c.t)).toEqual([10.0, 55.0]);
    expect(filterCuts(CUTS, "normal").map((c) => c.t)).toEqual([10.0, 25.5, 55.0]);
    expect(filterCuts(CUTS, "more").map((c) => c.t)).toEqual([10.0, 25.5, 40.0, 55.0]);
  });

  it("computes surrounding scene bounds", () => {
    expect(sceneBoundsAt(4.0, CUTS, 70)).toEqual({ start: 0, end: 10.0 });
    expect(sceneBoundsAt(18.0, CUTS, 70)).toEqual({ start: 10.0, end: 25.5 });
    expect(sceneBoundsAt(25.5, CUTS, 70)).toEqual({ start: 25.5, end: 40.0 });
    expect(sceneBoundsAt(62.0, CUTS, 70)).toEqual({ start: 55.0, end: 70 });
  });

  it("steps to adjacent cuts with small epsilon", () => {
    expect(adjacentSceneCut(20.0, CUTS, -1, 70)).toBe(10.0);
    expect(adjacentSceneCut(25.6, CUTS, -1, 70)).toBe(10.0);
    expect(adjacentSceneCut(5.0, CUTS, -1, 70)).toBe(0);
    expect(adjacentSceneCut(20.0, CUTS, 1, 70)).toBe(25.5);
    expect(adjacentSceneCut(25.5, CUTS, 1, 70)).toBe(40.0);
    expect(adjacentSceneCut(60.0, CUTS, 1, 70)).toBe(70);
  });

  it("snaps softly within tolerance", () => {
    expect(snapToCut(25.2, CUTS, 0.5)).toEqual({ t: 25.5, snapped: true });
    expect(snapToCut(22.0, CUTS, 0.5)).toEqual({ t: 22.0, snapped: false });
  });
});
