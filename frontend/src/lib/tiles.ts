/** A layer with millions of features cannot be drawn whole at country scale: one tile would have to hold every one of
 *  them. Below this zoom its tiles are not requested at all (the server enforces the same rule). */
export const HUGE = 2_000_000;
export const HUGE_MIN_ZOOM = 11;

export const minZoomFor = (featureCount?: number | null): number => ((featureCount ?? 0) > HUGE ? HUGE_MIN_ZOOM : 0);
