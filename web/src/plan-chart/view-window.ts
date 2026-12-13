// The stretch of time the chart's window shows.
//
// The chart is a fixed window onto the plan, like a map in a frame: pinching
// changes how much time the window holds and two fingers move it along. Only
// time is zoomed. Every panel keeps its own axis, its heading and its key, so
// the labels stay readable and in place at every zoom.
//
// Pure functions over milliseconds, so every gesture is a value a test can
// assert on.

export interface TimeWindow { from: number; to: number }

/** Eight quarters: close enough to read one, wide enough to see it in context. */
export const MIN_WINDOW_MS = 2 * 3_600_000;

const spanOf = (view: TimeWindow): number => view.to - view.from;

/** The nearest window of the same length that lies inside `full`. */
export const clampWindow = (view: TimeWindow, full: TimeWindow, minimum = MIN_WINDOW_MS): TimeWindow => {
  const whole = spanOf(full);
  if (!(whole > 0)) return full;
  const span = Math.min(whole, Math.max(Math.min(minimum, whole), spanOf(view)));
  if (!Number.isFinite(span) || !Number.isFinite(view.from)) return full;
  const from = Math.min(full.to - span, Math.max(full.from, view.from));
  return {from, to: from + span};
};

export const isWholeWindow = (view: TimeWindow, full: TimeWindow): boolean =>
  view.from <= full.from + 1 && view.to >= full.to - 1;

/**
 * Zoom by `factor` (above one looks closer), keeping `focalMs` at the same
 * share of the window. `share` is where the focal time should sit afterwards,
 * from 0 at the left edge to 1 at the right, which is how a pinch that also
 * moves keeps the time under the fingers under the fingers.
 */
export const zoomWindow = (
  view: TimeWindow, full: TimeWindow, factor: number, focalMs: number,
  share = (focalMs - view.from) / (spanOf(view) || 1), minimum = MIN_WINDOW_MS,
): TimeWindow => {
  if (!Number.isFinite(factor) || factor <= 0) return view;
  const whole = spanOf(full);
  const span = Math.min(whole, Math.max(Math.min(minimum, whole), spanOf(view) / factor));
  const from = focalMs - share * span;
  return clampWindow({from, to: from + span}, full, minimum);
};

export const panWindow = (view: TimeWindow, full: TimeWindow, deltaMs: number): TimeWindow =>
  clampWindow({from: view.from + deltaMs, to: view.to + deltaMs}, full, 0);

/** Move the window just far enough to hold [from, to). */
export const revealWindow = (view: TimeWindow, full: TimeWindow, from: number, to: number): TimeWindow => {
  if (from < view.from) return panWindow(view, full, from - view.from);
  if (to > view.to) return panWindow(view, full, to - view.to);
  return view;
};

const TICK_STEPS_MINUTES = [15, 30, 60, 120, 180, 360, 720, 1_440];

/** The finest clock step whose labels still have `labelPx` each. */
export const tickStepMinutes = (spanMs: number, plotPx: number, labelPx: number): number => {
  if (!(spanMs > 0) || !(plotPx > 0)) return 60;
  return TICK_STEPS_MINUTES.find(step => step * 60_000 / spanMs * plotPx >= labelPx) ?? 1_440;
};
