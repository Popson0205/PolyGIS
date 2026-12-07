/** The map grid's settings and the pure helpers behind it: which coordinate system the lines follow, round intervals,
 *  and how a coordinate is written (degrees, metres, kilometres or military grid digits). No DOM. */
import proj4 from "proj4";
import { toMgrs, utmZone } from "./milcoords";

export type XY = [number, number];
/** auto: the project's own system · graticule: latitude/longitude · measured: metres in the project's (or UTM) system · mgrs: military grid. */
export type GridKind = "auto" | "graticule" | "measured" | "mgrs";
export type GridStyle = "lines" | "dashed" | "ticks" | "crosses";
export type GridFormat = "dms" | "dd" | "m" | "km";
export interface GridEdges { top: boolean; right: boolean; bottom: boolean; left: boolean }

/** What is stored on a map frame. Everything after `labels` is optional, so layouts saved before it existed load unchanged:
 *  `on` was "grid shown", and it still is; lines and labels are now separate, so lines can go while the labels stay. */
export interface GridSpec {
  on: boolean; interval: number | null; labels: boolean;
  kind?: GridKind; lines?: boolean; style?: GridStyle; color?: string; width?: number; fontSize?: number; format?: GridFormat; edges?: Partial<GridEdges>;
}
export interface GridResolved {
  interval: number | null; labels: boolean; kind: GridKind; lines: boolean; style: GridStyle; color: string;
  width: number | null; fontSize: number | null; format: GridFormat | null; edges: GridEdges;
}

export const GRID_KINDS: { id: GridKind; name: string }[] = [
  { id: "auto", name: "Project system" }, { id: "graticule", name: "Graticule (latitude / longitude)" },
  { id: "measured", name: "Measured grid (metres)" }, { id: "mgrs", name: "Military grid (MGRS)" },
];
export const GRID_STYLES: { id: GridStyle; name: string }[] = [
  { id: "lines", name: "Solid lines" }, { id: "dashed", name: "Dashed lines" }, { id: "ticks", name: "Ticks at the edge" }, { id: "crosses", name: "Crosses" },
];
export const GRID_FORMATS: Record<"graticule" | "measured", { id: GridFormat; name: string }[]> = {
  graticule: [{ id: "dms", name: "Degrees, minutes, seconds" }, { id: "dd", name: "Decimal degrees" }],
  measured: [{ id: "m", name: "Metres" }, { id: "km", name: "Kilometres" }],
};

const KINDS = new Set<string>(["auto", "graticule", "measured", "mgrs"]);
const STYLES = new Set<string>(["lines", "dashed", "ticks", "crosses"]);
const FORMATS = new Set<string>(["dms", "dd", "m", "km"]);
const pos = (v: unknown) => (typeof v === "number" && v > 0 && Number.isFinite(v) ? v : null);

/** The grid's settings with every default filled in and anything unrecognised ignored. */
export function gridSettings(g: Partial<GridSpec> & { interval: number | null; labels: boolean }): GridResolved {
  const e = g.edges ?? {};
  return {
    interval: pos(g.interval), labels: !!g.labels,
    kind: g.kind && KINDS.has(g.kind) ? g.kind : "auto",
    lines: g.lines !== false,
    style: g.style && STYLES.has(g.style) ? g.style : "lines",
    color: typeof g.color === "string" && /^#[0-9a-f]{6}$/i.test(g.color) ? g.color : "#4b5563",
    width: pos(g.width), fontSize: pos(g.fontSize),
    format: g.format && FORMATS.has(g.format) ? g.format : null,
    edges: { top: e.top !== false, right: e.right !== false, bottom: e.bottom !== false, left: e.left !== false },
  };
}

// ---------- the coordinate system the lines follow ----------
export interface GridSystem { to: (lng: number, lat: number) => XY; geographic: boolean; utm?: { zone: number; south: boolean } }
interface SystemCtx { crs?: { geographic?: boolean }; toCrs?: (lng: number, lat: number) => XY }

const utmDef = (zone: number, south: boolean) => `+proj=utm +zone=${zone}${south ? " +south" : ""} +datum=WGS84 +units=m +no_defs`;
function utmSystem(lng: number, lat: number): GridSystem {
  const zone = utmZone(lng, lat), south = lat < 0;
  const c = proj4("EPSG:4326", utmDef(zone, south));
  return { to: (a, b) => c.forward([a, b]) as XY, geographic: false, utm: { zone, south } };
}

/** The system a grid of this kind is drawn in; `centre` is the middle of the map frame as longitude/latitude. */
export function gridSystem(kind: GridKind, ctx: SystemCtx, centre: XY): GridSystem {
  const own: GridSystem = { to: ctx.toCrs ?? ((lng, lat): XY => [lng, lat]), geographic: !ctx.crs || !!ctx.crs.geographic };
  if (kind === "graticule") return { to: (lng, lat): XY => [lng, lat], geographic: true };
  if (kind === "mgrs") return utmSystem(centre[0], centre[1]);
  if (kind === "measured" && own.geographic) return utmSystem(centre[0], centre[1]);
  return own;
}

// ---------- round intervals ----------
const DEG_STEPS = [1, 2, 5, 10, 15, 30].map((s) => s / 3600).concat([1, 2, 5, 10, 15, 30].map((m) => m / 60), [1, 2, 5, 10, 15, 30]);
/** A degree interval that is a whole number of seconds, minutes or degrees, giving about five lines across `span`. */
export function niceDegrees(span: number) {
  const raw = Math.max(span, 1e-9) / 5;
  return DEG_STEPS.reduce((a, b) => (Math.abs(Math.log(b / raw)) < Math.abs(Math.log(a / raw)) ? b : a));
}
/** A military grid interval: 100 m, 1 km, 10 km or 100 km, whichever gives about five lines across `span` metres. */
export function mgrsInterval(span: number) {
  const p = Math.round(Math.log10(Math.max(span, 1) / 5));
  return 10 ** Math.min(5, Math.max(2, p));
}

// ---------- writing a coordinate ----------
export const dmsLabel = (v: number, posL: string, negL: string) => {
  const total = Math.round(Math.abs(v) * 3600), d = Math.floor(total / 3600), m = Math.floor((total % 3600) / 60), s = total % 60;
  return `${d}°${String(m).padStart(2, "0")}'${s ? `${String(s).padStart(2, "0")}"` : ""}${v >= 0 ? posL : negL}`;
};
export const ddLabel = (v: number, step: number, posL: string, negL: string) => {
  let places = 0;                                          // as many decimals as the interval needs: 0.5 -> 1, 0.25 -> 2
  while (places < 6 && Math.abs(step * 10 ** places - Math.round(step * 10 ** places)) > 1e-7) places++;
  return `${Math.abs(v).toFixed(places)}°${v >= 0 ? posL : negL}`;
};
export const metresLabel = (v: number) => Math.round(v).toLocaleString("en-GB").replace(/,/g, " ");
export const kmLabel = (v: number, step: number) => {
  const places = step >= 1000 ? 0 : step >= 100 ? 1 : 2;
  return (v / 1000).toLocaleString("en-GB", { minimumFractionDigits: places, maximumFractionDigits: places }).replace(/,/g, " ");
};
/** Military maps print the kilometre digits inside the 100 km square: "52", "53"…; at 100 m, three digits; at 100 km, the whole kilometre. */
export const mgrsLabel = (v: number, step: number) => {
  if (step >= 100000) return String(Math.round(v / 1000));
  if (step >= 1000) return String(Math.floor(v / 1000) % 100).padStart(2, "0");
  return String(Math.floor(v / 100) % 1000).padStart(3, "0");
};
/** "32UMV": the grid zone and 100 km square the middle of the frame is in, printed once on a military grid. */
export function mgrsZone(lng: number, lat: number): string | null {
  try { return toMgrs(lng, lat, 0, true); } catch { return null; }
}
