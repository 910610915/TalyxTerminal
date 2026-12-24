/* Min-max preserving bucket downsampler for large time-series (200k+ points -> <= 2,000 plotted points in < 5ms).
   Preserves exact first, last, local minimum, and local maximum per bucket so equity peaks and drawdown troughs never vanish. */

export function downsamplePairs(
  points: readonly [number, number][],
  maxPoints = 2000,
): [number, number][] {
  const n = points.length;
  if (n <= maxPoints || maxPoints < 4) return points.slice() as [number, number][];
  const buckets = Math.max(1, Math.floor((maxPoints - 2) / 2));
  const out: [number, number][] = [points[0]];
  const span = (n - 2) / buckets;
  for (let b = 0; b < buckets; b += 1) {
    const start = 1 + Math.floor(b * span);
    const end = Math.min(n - 1, 1 + Math.floor((b + 1) * span));
    if (start >= end) continue;
    let minIdx = start;
    let maxIdx = start;
    let minVal = points[start][1];
    let maxVal = points[start][1];
    for (let i = start + 1; i < end; i += 1) {
      const val = points[i][1];
      if (val < minVal) { minVal = val; minIdx = i; }
      if (val > maxVal) { maxVal = val; maxIdx = i; }
    }
    if (minIdx === maxIdx) {
      out.push(points[minIdx]);
    } else if (minIdx < maxIdx) {
      out.push(points[minIdx], points[maxIdx]);
    } else {
      out.push(points[maxIdx], points[minIdx]);
    }
  }
  out.push(points[n - 1]);
  return out;
}

export function downsampleParallelArrays<X>(
  xs: readonly X[],
  ys: readonly unknown[],
  maxPoints = 2000,
): { x: X[]; y: unknown[] } {
  const n = Math.min(xs.length, ys.length);
  if (n <= maxPoints || maxPoints < 4) {
    return { x: xs.slice(0, n) as X[], y: ys.slice(0, n) };
  }
  const buckets = Math.max(1, Math.floor((maxPoints - 2) / 2));
  const outX: X[] = [xs[0]];
  const outY: unknown[] = [ys[0]];
  const span = (n - 2) / buckets;
  for (let b = 0; b < buckets; b += 1) {
    const start = 1 + Math.floor(b * span);
    const end = Math.min(n - 1, 1 + Math.floor((b + 1) * span));
    if (start >= end) continue;
    let minIdx = -1;
    let maxIdx = -1;
    let minVal = Infinity;
    let maxVal = -Infinity;
    for (let i = start; i < end; i += 1) {
      const raw = ys[i];
      if (typeof raw !== "number" || !Number.isFinite(raw)) continue;
      if (raw < minVal) { minVal = raw; minIdx = i; }
      if (raw > maxVal) { maxVal = raw; maxIdx = i; }
    }
    if (minIdx === -1) {
      outX.push(xs[start]);
      outY.push(ys[start]);
    } else if (minIdx === maxIdx) {
      outX.push(xs[minIdx]);
      outY.push(ys[minIdx]);
    } else if (minIdx < maxIdx) {
      outX.push(xs[minIdx], xs[maxIdx]);
      outY.push(ys[minIdx], ys[maxIdx]);
    } else {
      outX.push(xs[maxIdx], xs[minIdx]);
      outY.push(ys[maxIdx], ys[minIdx]);
    }
  }
  outX.push(xs[n - 1]);
  outY.push(ys[n - 1]);
  return { x: outX, y: outY };
}
