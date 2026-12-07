/** Paper sizes in millimetres (the short side first), the way QGIS and ArcGIS list them, plus a custom size. Pure: no DOM. */
export type StandardPage =
  | "A0" | "A1" | "A2" | "A3" | "A4" | "A5"
  | "B0" | "B1" | "B2" | "B3" | "B4" | "B5"
  | "Letter" | "Legal" | "Tabloid" | "ANSI C" | "ANSI D" | "ANSI E";
export type PageId = StandardPage | "Custom";

export const PAGES: Record<StandardPage, [number, number]> = {
  A4: [210, 297], A3: [297, 420], A2: [420, 594], A1: [594, 841], A0: [841, 1189], A5: [148, 210],
  B5: [176, 250], B4: [250, 353], B3: [353, 500], B2: [500, 707], B1: [707, 1000], B0: [1000, 1414],
  Letter: [215.9, 279.4], Legal: [215.9, 355.6], Tabloid: [279.4, 431.8],
  "ANSI C": [431.8, 558.8], "ANSI D": [558.8, 863.6], "ANSI E": [863.6, 1117.6],
};

/** The groups the size picker shows, in order. */
export const PAGE_GROUPS: { name: string; ids: StandardPage[] }[] = [
  { name: "ISO A", ids: ["A0", "A1", "A2", "A3", "A4", "A5"] },
  { name: "ISO B", ids: ["B0", "B1", "B2", "B3", "B4", "B5"] },
  { name: "North American", ids: ["Letter", "Legal", "Tabloid", "ANSI C", "ANSI D", "ANSI E"] },
];

/** A custom page may be 50 mm to 5 m on a side: small enough to print on, large enough for a wall map. */
export const CUSTOM_MIN = 50;
export const CUSTOM_MAX = 5000;
export type Custom = [number, number];

const clamp = (v: number) => Math.min(CUSTOM_MAX, Math.max(CUSTOM_MIN, Number.isFinite(v) ? v : CUSTOM_MIN));
/** A custom size kept as [short side, long side], inside the limits. */
export const customOf = (w: number, h: number): Custom => { const a = clamp(w), b = clamp(h); return a <= b ? [a, b] : [b, a]; };

/** A page's [short, long] sides: a standard size, or the custom one (A4 when none was given). */
export function pageDims(page: PageId | string, custom?: Custom | null): [number, number] {
  if (page === "Custom") return custom && custom.length === 2 ? customOf(custom[0], custom[1]) : PAGES.A4;
  return PAGES[page as StandardPage] ?? PAGES.A4;
}

export const isPageId = (p: unknown): p is PageId => p === "Custom" || (typeof p === "string" && p in PAGES);
export const pageLabel = (id: StandardPage) => `${id}  ·  ${PAGES[id][0]} × ${PAGES[id][1]} mm`;
