/* Freehand strokes as the continuous tools (the brush, the highlighter) sample them: every pointer position while the
   button is down, except the ones too close to the last to be seen and the ones past the document's point limit. The
   stroke is therefore the hand's path, not a line from where the press was to where the release happened. Pure, so the
   accumulation is testable without the controller's DOM. */
export interface StrokeSample {
  x: number;
  y: number;
}

/** A sample this close to the last kept one lands on the same pixels: dropping it keeps a slow pointer from spending
    the document's points on what would look like one point. */
export const MIN_STROKE_STEP = 1.5;
/** The backend's `Drawing.points` limit; a longer stroke would be refused when it is committed. */
export const MAX_STROKE_POINTS = 4096;

/** The stroke with one more sample; the same array when the sample is too close to the last one or the stroke is full,
    so a caller can tell that nothing was added by identity. */
export function extendStroke(samples: readonly StrokeSample[], sample: StrokeSample): readonly StrokeSample[] {
  if (samples.length >= MAX_STROKE_POINTS) return samples;
  const last = samples[samples.length - 1];
  if (last !== undefined && Math.hypot(sample.x - last.x, sample.y - last.y) < MIN_STROKE_STEP) return samples;
  return [...samples, sample];
}
