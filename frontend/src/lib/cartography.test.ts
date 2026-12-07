import { describe, expect, it } from "vitest";
import { DEFAULTS, gridOps, pageSize, sheetFrames, type LayoutSettings, type Op } from "./layout";
import { docFrom, elementOps, templateDoc, type ScaleBarEl } from "./layoutDoc";
import { CUSTOM_MAX, CUSTOM_MIN, PAGES, customOf, isPageId, pageDims } from "./paper";
import { barLength, niceLength } from "./scaleUnits";
import { dmsLabel, ddLabel, mgrsInterval, mgrsLabel, niceDegrees } from "./gridSpec";

const S: LayoutSettings = { ...DEFAULTS, title: "Test", center: [6.53, 9.65], scale: 25000 };
const ctx = { layers: [] };
const frame = sheetFrames(S).frame;
const kinds = (ops: Op[]) => ({ lines: ops.filter((o) => o.k === "line"), texts: ops.filter((o): o is Extract<Op, { k: "text" }> => o.k === "text") });

describe("paper sizes", () => {
  it("lists ISO A and B, North American and custom sizes in millimetres", () => {
    expect(PAGES.A5).toEqual([148, 210]);
    expect(PAGES.B1).toEqual([707, 1000]);
    expect(PAGES["ANSI D"]).toEqual([558.8, 863.6]);
    expect(isPageId("ANSI E")).toBe(true); expect(isPageId("Custom")).toBe(true); expect(isPageId("A9")).toBe(false);
  });
  it("turns a custom size into [short, long] inside the limits, and orients it like any other page", () => {
    expect(customOf(900, 600)).toEqual([600, 900]);
    expect(customOf(1, 99999)).toEqual([CUSTOM_MIN, CUSTOM_MAX]);
    expect(pageSize({ page: "Custom", orientation: "landscape", custom: [600, 900] })).toEqual([900, 600]);
    expect(pageSize({ page: "Custom", orientation: "portrait", custom: [600, 900] })).toEqual([600, 900]);
    expect(pageDims("Custom")).toEqual(PAGES.A4);                    // no custom size given: A4, never a broken page
    expect(pageSize({ page: "A3", orientation: "portrait" })).toEqual([297, 420]);
  });
  it("keeps a custom page when a saved layout is loaded, and falls back to A4 for an unknown one", () => {
    const d = templateDoc({ ...S, page: "Custom", custom: [500, 700] });
    expect(d.page).toBe("Custom");
    const back = docFrom(JSON.parse(JSON.stringify(d)), { center: S.center, scale: S.scale, title: "x" });
    expect(back.custom).toEqual([500, 700]);
    expect(pageSize(back)).toEqual([700, 500]);
    expect(docFrom({ v: 2, page: "Z9", orientation: "portrait", elements: [] }, { center: S.center, scale: 1, title: "x" }).page).toBe("A4");
  });
});

describe("scale bar units", () => {
  it("picks round lengths in the chosen unit", () => {
    expect(niceLength(7300)).toBe(5000);
    expect(barLength("km", 12000)).toMatchObject({ unit: "km", value: 10, metres: 10000 });
    expect(barLength("ft", 3000)).toMatchObject({ unit: "ft", value: 5000 });      // 3000 m is 9843 ft: the round bar is 5000 ft
    expect(barLength("ft", 3000).metres).toBeCloseTo(1524, 6);
    expect(barLength("mi", 20000)).toMatchObject({ unit: "mi", value: 10 });
    expect(barLength("nmi", 20000)).toMatchObject({ unit: "nmi", value: 10 });
    expect(barLength("auto", 800).unit).toBe("m");
    expect(barLength("auto", 8000).unit).toBe("km");
  });
  const bar = (p: Partial<ScaleBarEl>) => {
    const d = templateDoc(S);
    const e = { ...(d.elements.find((x) => x.kind === "scalebar") as ScaleBarEl), ...p };
    return kinds(elementOps(e, d, ctx));
  };
  it("labels the bar in km, miles or feet, and keeps the old look by default", () => {
    expect(bar({}).texts.map((t) => t.s).join("|")).toMatch(/Scale 1:25,000/);
    const km = bar({ unit: "km" }).texts.map((t) => t.s);
    expect(km.some((t) => t.endsWith(" km"))).toBe(true);
    expect(bar({ unit: "mi" }).texts.some((t) => t.s.endsWith(" mi"))).toBe(true);
    expect(bar({ unit: "ft" }).texts.some((t) => t.s.endsWith(" ft"))).toBe(true);
  });
  it("draws the number of divisions asked for, as blocks or as a line with ticks", () => {
    const blocks = (n: number, style?: ScaleBarEl["style"]) => {
      const d = templateDoc(S);
      const e = { ...(d.elements.find((x) => x.kind === "scalebar") as ScaleBarEl), divisions: n, style };
      return elementOps(e, d, ctx);
    };
    expect(blocks(4).filter((o) => o.k === "rect")).toHaveLength(4);
    expect(blocks(6).filter((o) => o.k === "rect")).toHaveLength(6);
    expect(blocks(3, "line").filter((o) => o.k === "line")).toHaveLength(1 + 4);      // the baseline and four ticks
    expect(blocks(2, "hollow").filter((o) => o.k === "rect").every((o) => o.k === "rect" && o.fill === "#ffffff")).toBe(true);
  });
});

describe("grid kinds", () => {
  it("writes degrees as DMS or decimals, with round intervals", () => {
    expect(dmsLabel(6.5, "E", "W")).toBe("6°30'E");
    expect(dmsLabel(-9.508333, "N", "S")).toBe("9°30'30\"S");
    expect(ddLabel(6.5, 0.5, "E", "W")).toBe("6.5°E");
    expect(ddLabel(6.25, 0.25, "E", "W")).toBe("6.25°E");
    expect(niceDegrees(2.5)).toBe(0.5);
    expect(niceDegrees(0.05)).toBeCloseTo(30 / 3600, 8);                           // 0.01° across is 36": a 30" interval
    expect(mgrsInterval(8000)).toBe(1000);
    expect(mgrsInterval(80000)).toBe(10000);
    expect(mgrsLabel(352000, 1000)).toBe("52"); expect(mgrsLabel(4352500, 100)).toBe("525");
  });
  it("draws a graticule in degrees even when the project is in metres", () => {
    const g = kinds(gridOps(frame, S.center, S.scale, { on: true, interval: null, labels: true, kind: "graticule" },
      { layers: [], toCrs: (lng, lat) => [lng * 1e5, lat * 1e5], crs: { epsg: 1, name: "x", proj4: "", geographic: false, unit: "m" } }, 1));
    expect(g.lines.length).toBeGreaterThan(2);
    expect(g.texts.every((t) => /°.*[NSEW]$/.test(t.s))).toBe(true);
  });
  it("gives decimal-degree grids decimal-friendly steps", () => {
    const g = kinds(gridOps(frame, S.center, S.scale, { on: true, interval: null, labels: true, kind: "graticule", format: "dd" }, ctx, 1));
    expect(g.texts.length).toBeGreaterThan(2);
    expect(g.texts.every((t) => /^\d+(\.\d+)?°[NSEW]$/.test(t.s))).toBe(true);
  });
  it("draws a measured UTM grid in metres on a geographic project, and says which zone", () => {
    const g = kinds(gridOps(frame, S.center, S.scale, { on: true, interval: 1000, labels: true, kind: "measured" }, ctx, 1));
    expect(g.lines.length).toBeGreaterThan(2);
    expect(g.texts.some((t) => /UTM zone 32N/.test(t.s))).toBe(true);
    expect(g.texts.filter((t) => !/UTM/.test(t.s)).every((t) => /^\d{1,3}( \d{3})*$/.test(t.s))).toBe(true);
  });
  it("draws a military grid with kilometre digits and the grid zone", () => {
    const g = kinds(gridOps(frame, S.center, S.scale, { on: true, interval: 1000, labels: true, kind: "mgrs" }, ctx, 1));
    expect(g.lines.length).toBeGreaterThan(2);
    const caption = g.texts.find((t) => t.s.startsWith("MGRS"));
    expect(caption?.s).toMatch(/^MGRS 32P [A-Z]{2} · 1 km grid$/);
    expect(g.texts.filter((t) => !t.s.startsWith("MGRS")).every((t) => /^\d\d$/.test(t.s))).toBe(true);
  });
});

describe("lines and labels are separate", () => {
  const spec = { on: true, interval: null, labels: true };
  it("keeps the coordinates when the lines are switched off", () => {
    const both = kinds(gridOps(frame, S.center, S.scale, spec, ctx, 1));
    const labelsOnly = kinds(gridOps(frame, S.center, S.scale, { ...spec, lines: false }, ctx, 1));
    expect(both.lines.length).toBeGreaterThan(0);
    expect(labelsOnly.lines).toHaveLength(0);
    expect(labelsOnly.texts.map((t) => t.s)).toEqual(both.texts.map((t) => t.s));
  });
  it("keeps the lines when the labels are switched off", () => {
    const g = kinds(gridOps(frame, S.center, S.scale, { ...spec, labels: false }, ctx, 1));
    expect(g.lines.length).toBeGreaterThan(0); expect(g.texts).toHaveLength(0);
  });
  it("labels only the edges asked for", () => {
    const all = kinds(gridOps(frame, S.center, S.scale, spec, ctx, 1)).texts;
    const none = kinds(gridOps(frame, S.center, S.scale, { ...spec, edges: { top: false, bottom: false, left: false, right: false } }, ctx, 1)).texts;
    const lr = kinds(gridOps(frame, S.center, S.scale, { ...spec, edges: { top: false, bottom: false } }, ctx, 1)).texts;
    expect(none).toHaveLength(0);
    expect(lr.length).toBeGreaterThan(0); expect(lr.length).toBeLessThan(all.length);
    expect(lr.every((t) => t.angle === 90)).toBe(true);                // only the rotated labels of the left and right edges
  });
  it("draws dashed lines, ticks at the edge, or crosses", () => {
    const solid = kinds(gridOps(frame, S.center, S.scale, spec, ctx, 1)).lines as Extract<Op, { k: "line" }>[];
    const dashed = kinds(gridOps(frame, S.center, S.scale, { ...spec, style: "dashed" }, ctx, 1)).lines as Extract<Op, { k: "line" }>[];
    const ticks = kinds(gridOps(frame, S.center, S.scale, { ...spec, style: "ticks" }, ctx, 1)).lines as Extract<Op, { k: "line" }>[];
    const crosses = kinds(gridOps(frame, S.center, S.scale, { ...spec, style: "crosses" }, ctx, 1)).lines as Extract<Op, { k: "line" }>[];
    expect(solid.every((l) => !l.dash)).toBe(true);
    expect(dashed.length).toBe(solid.length); expect(dashed.every((l) => !!l.dash)).toBe(true);
    expect(ticks.length).toBeGreaterThan(0); expect(ticks.every((l) => l.pts.length === 2 && Math.hypot(l.pts[1][0] - l.pts[0][0], l.pts[1][1] - l.pts[0][1]) < 5)).toBe(true);
    expect(crosses.length).toBeGreaterThan(0); expect(crosses.length % 2).toBe(0);
  });
  it("applies the colour, width and text size chosen, and ignores bad values", () => {
    const g = gridOps(frame, S.center, S.scale, { ...spec, color: "#ff0000", width: 0.5, fontSize: 9 }, ctx, 1);
    expect(g.filter((o) => o.k === "line").every((o) => o.k === "line" && o.stroke === "#ff0000" && o.lw === 0.5)).toBe(true);
    expect(g.filter((o) => o.k === "text").every((o) => o.k === "text" && o.pt === 9)).toBe(true);
    const bad = gridOps(frame, S.center, S.scale, { ...spec, color: "red", width: -2, kind: "nonsense" as never, style: "wavy" as never }, ctx, 1);
    expect(bad.filter((o) => o.k === "line").every((o) => o.k === "line" && o.stroke === "#4b5563")).toBe(true);
  });
  it("draws a layout saved before these settings existed exactly as it was", () => {
    const old = gridOps(frame, S.center, S.scale, { on: true, interval: null, labels: true }, ctx, 1);
    const k = kinds(old);
    expect(k.lines.length).toBeGreaterThan(0); expect(k.texts.length).toBeGreaterThan(0);
    expect(k.texts.every((t) => /^\d+°\d\d'(\d\d")?[NSEW]$/.test(t.s))).toBe(true);
  });
});

describe("coordinates on every edge", () => {
  it("writes longitudes along the top and bottom of a graticule, not only latitudes up the sides", () => {
    const t = kinds(gridOps(frame, S.center, S.scale, { on: true, interval: null, labels: true, kind: "graticule" }, ctx, 1)).texts;
    expect(t.filter((x) => x.base === "bottom" && /E$/.test(x.s)).length).toBeGreaterThan(1);      // top edge
    expect(t.filter((x) => x.base === "top" && /E$/.test(x.s)).length).toBeGreaterThan(1);         // bottom edge
    expect(t.filter((x) => x.angle === 90 && /N$/.test(x.s)).length).toBeGreaterThan(1);           // left and right edges
  });
});

describe("zoom and drawing tools", () => {
  it("steps the map scale along the standard scales, in and out", async () => {
    const { zoomStep } = await import("./layoutDoc");
    expect(zoomStep(10000, 1)).toBe(5000); expect(zoomStep(10000, -1)).toBe(25000);
    expect(zoomStep(12000, 1)).toBe(10000); expect(zoomStep(12000, -1)).toBe(25000);
    expect(zoomStep(500, 1)).toBe(250); expect(zoomStep(5000000, -1)).toBe(10000000);
  });
  it("draws a line, an arrow with heads, a dashed line and an ellipse", async () => {
    const { makeElement, elementOps } = await import("./layoutDoc");
    const d = templateDoc(S);
    const box = { x: 20, y: 20, w: 60, h: 3 };
    const line = makeElement(d, "line", box) as Extract<ReturnType<typeof makeElement>, { kind: "line" }>;
    const plain = elementOps(line, d, ctx);
    expect(plain).toHaveLength(1);
    const l = plain[0] as Extract<Op, { k: "line" }>;
    expect(l.pts).toEqual([[20, 21.5], [80, 21.5]]);
    const arrow = elementOps({ ...line, arrow: "end" }, d, ctx);
    expect(arrow.filter((o) => o.k === "poly")).toHaveLength(1);
    const tip = (arrow.find((o) => o.k === "poly") as Extract<Op, { k: "poly" }>).pts[0];
    expect(tip[0]).toBeCloseTo(80, 6);                                                        // the head's tip is at the end of the line
    expect(elementOps({ ...line, arrow: "both" }, d, ctx).filter((o) => o.k === "poly")).toHaveLength(2);
    expect(elementOps({ ...line, reverse: true, arrow: "end" }, d, ctx).find((o) => o.k === "poly")).toMatchObject({ pts: [[20, 21.5], expect.anything(), expect.anything()] });
    expect((elementOps({ ...line, dashed: true }, d, ctx)[0] as Extract<Op, { k: "line" }>).dash).toBeTruthy();
    const diag = elementOps({ ...line, dir: "up", x: 0, y: 0, w: 10, h: 10 }, d, ctx)[0] as Extract<Op, { k: "line" }>;
    expect(diag.pts).toEqual([[0, 10], [10, 0]]);
    const ell = makeElement(d, "ellipse", { x: 0, y: 0, w: 20, h: 10 });
    const e = elementOps({ ...ell, fill: "#ff0000" } as never, d, ctx);
    expect(e[0].k).toBe("poly");
    const outline = elementOps(ell, d, ctx)[0] as Extract<Op, { k: "line" }>;
    expect(outline.k).toBe("line"); expect(outline.pts[0][0]).toBeCloseTo(20, 6); expect(outline.pts[18][1]).toBeCloseTo(10, 6);
    expect(elementOps({ ...ell, border: null } as never, d, ctx)).toEqual([]);
  });
  it("keeps lines and ellipses when a saved layout is loaded", () => {
    const d = templateDoc(S);
    const back = docFrom(JSON.parse(JSON.stringify({ ...d, elements: [...d.elements, { id: "z", kind: "line", name: "Arrow", x: 1, y: 1, w: 9, h: 3, visible: true, locked: false, dir: "h", reverse: false, color: "#000000", width: 0.5, dashed: false, arrow: "end" }] })), { center: S.center, scale: S.scale, title: "x" });
    expect(back.elements.some((x) => x.kind === "line")).toBe(true);
  });
});
