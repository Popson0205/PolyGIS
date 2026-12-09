import { describe, expect, it } from "vitest";

import { HUGE_MIN_ZOOM, minZoomFor } from "./tiles";

describe("minZoomFor", () => {
  it("draws ordinary and large layers from the start", () => {
    expect(minZoomFor(0)).toBe(0);
    expect(minZoomFor(null)).toBe(0);
    expect(minZoomFor(468_407)).toBe(0);
  });
  it("holds back layers of millions of features until you zoom in", () => {
    expect(minZoomFor(16_719_281)).toBe(HUGE_MIN_ZOOM);
  });
});
