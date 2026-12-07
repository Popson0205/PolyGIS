/** Scale bar units and round lengths. Pure: no DOM. */
export type ScaleUnit = "auto" | "m" | "km" | "mi" | "ft" | "nmi";
export type BarStyle = "alternating" | "hollow" | "line";

export const SCALE_UNITS: { id: ScaleUnit; name: string }[] = [
  { id: "auto", name: "Automatic (m / km)" }, { id: "m", name: "Metres" }, { id: "km", name: "Kilometres" },
  { id: "mi", name: "Miles" }, { id: "ft", name: "Feet" }, { id: "nmi", name: "Nautical miles" },
];
export const BAR_STYLES: { id: BarStyle; name: string }[] = [
  { id: "alternating", name: "Alternating blocks" }, { id: "hollow", name: "Hollow blocks" }, { id: "line", name: "Line with ticks" },
];

const METRES: Record<Exclude<ScaleUnit, "auto">, number> = { m: 1, km: 1000, mi: 1609.344, ft: 0.3048, nmi: 1852 };
const SHORT: Record<Exclude<ScaleUnit, "auto">, string> = { m: "m", km: "km", mi: "mi", ft: "ft", nmi: "nmi" };

/** The largest round number (1, 2, 2.5, 5 times a power of ten) that is no more than `max`. */
export function niceLength(max: number): number {
  const p = 10 ** Math.floor(Math.log10(Math.max(max, 1e-9)));
  return [1, 2, 2.5, 5, 10].map((n) => n * p).filter((v) => v <= max).pop() ?? p;
}

/** A round bar length no longer than `maxMetres`, in the chosen unit (automatic: metres below 1 km, else km). */
export function barLength(unit: ScaleUnit, maxMetres: number) {
  const u: Exclude<ScaleUnit, "auto"> = unit === "auto" || !(unit in METRES) ? (maxMetres >= 1000 ? "km" : "m") : unit;
  const value = niceLength(maxMetres / METRES[u]);
  return { unit: SHORT[u], value, metres: value * METRES[u] };
}

export const fmt = (v: number) => Number(v.toPrecision(4)).toString();
