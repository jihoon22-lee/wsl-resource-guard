export interface PlotPoint {
  ts: number;
  value: number | null;
  aggregation?: 'min' | 'max';
  low?: number;
  high?: number;
  start?: number;
  end?: number;
  gapBefore?: boolean;
  cadence?: number;
}

export function nearestPoint(points: PlotPoint[], at: number, min: number, max: number): PlotPoint | null {
  let nearest: PlotPoint | null = null;
  let distance = Infinity;
  for (const point of points) {
    if (point.ts < min || point.ts > max) continue;
    const d = Math.max((point.start ?? point.ts) - at, at - (point.end ?? point.ts), 0);
    if (d < distance) {
      nearest = point;
      distance = d;
    }
  }
  // A null observation blocks snapping through it to a distant good reading.
  if (nearest?.value == null || distance > (nearest.cadence ?? 300)) return null;
  return nearest;
}

export function segments(points: PlotPoint[], min: number, max: number): PlotPoint[][] {
  const output: PlotPoint[][] = [];
  let active: PlotPoint[] = [];
  for (const p of points) {
    if (p.ts < min || p.ts > max) continue;
    const prev = active.at(-1);
    const missing = p.value == null || !Number.isFinite(p.value);
    if (prev && (missing || p.gapBefore ||
      (p.start ?? p.ts) - (prev.end ?? prev.ts) > 2 * Math.max(p.cadence ?? 300, prev.cadence ?? 300))) {
      output.push(active);
      active = [];
    }
    if (!missing) active.push(p);
  }
  if (active.length) output.push(active);
  return output;
}

export function plotPaths(points: PlotPoint[], domain: [number, number],
  x: (n: number) => number, y: (n: number) => number,
  area: boolean, baseline: Map<number, number> | null, floor: number) {
  const lines: string[] = [];
  const areas: string[] = [];
  const bands: string[] = [];
  const pair = (ts: number, value: number) => `${x(ts).toFixed(1)} ${y(value).toFixed(1)}`;
  for (const group of segments(points, ...domain)) {
    const top: string[] = [];
    const bottom: string[] = [];
    for (const p of group) {
      const base = baseline?.get(p.ts) ?? floor;
      const value = baseline ? base + Math.max(0, p.value!) : p.value!;
      baseline?.set(p.ts, value);
      top.push(pair(p.ts, value));
      if (area || baseline) bottom.push(pair(p.ts, base));
      if (p.low != null && p.high != null && p.low < p.high) {
        const start = Math.max(domain[0], p.start ?? p.ts);
        const end = Math.min(domain[1], p.end ?? p.ts);
        bands.push(`M${pair(start, p.high)} H${x(end).toFixed(1)} V${y(p.low).toFixed(1)} H${x(start).toFixed(1)} Z`);
      }
    }
    const path = 'M' + top.join(' L');
    lines.push(path + (top.length === 1 ? ' l0.5 0' : ''));
    if (bottom.length && top.length > 1) areas.push(path + ' L' + bottom.reverse().join(' L') + ' Z');
  }
  return { linePath: lines.join(' '), areaPath: areas.join(' '), bandPath: bands.join(' ') };
}
