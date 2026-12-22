import { useRef, useState } from 'preact/hooks';
import { fmtAxisTime, fmtTime } from '../format';

export interface SeriesDef {
  id: string;
  label: string;
  colorClass: string;
  points: Array<{ ts: number; value: number | null }>;
  dashed?: boolean;
  area?: boolean;
}

export interface ThresholdLine {
  value: number;
  label: string;
  tone: 'warn' | 'crit';
}

export function GaugeBar({
  percent,
  tone = 'accent',
  label,
}: {
  percent: number | null | undefined;
  tone?: 'ok' | 'warn' | 'crit' | 'accent';
  label?: string;
}) {
  const clamped = percent == null || !Number.isFinite(percent) ? 0 : Math.max(0, Math.min(100, percent));
  return (
    <svg
      class={`gauge-svg tone-${tone}`}
      viewBox="0 0 100 6"
      preserveAspectRatio="none"
      role="img"
      aria-label={label || `${clamped.toFixed(0)}%`}
    >
      <rect class="gauge-track" x="0" y="0" width="100" height="6" rx="3" />
      {clamped > 0 && <rect class="gauge-fill" x="0" y="0" width={clamped.toFixed(2)} height="6" rx="3" />}
    </svg>
  );
}

export function Sparkline({
  values,
  label = '추이',
}: {
  values: Array<number | null | undefined>;
  label?: string;
}) {
  const valid = values.filter((v): v is number => typeof v === 'number' && Number.isFinite(v));
  if (valid.length < 2) {
    return <span class="sparkline-empty" aria-hidden="true">—</span>;
  }
  const min = Math.min(...valid);
  const max = Math.max(...valid);
  const span = max - min || 1;
  const w = 68;
  const h = 20;
  const pad = 2;
  const parts: string[] = [];
  let penDown = false;
  values.forEach((v, idx) => {
    if (typeof v !== 'number' || !Number.isFinite(v)) {
      penDown = false;
      return;
    }
    const x = pad + (idx / Math.max(1, values.length - 1)) * (w - pad * 2);
    const y = h - pad - ((v - min) / span) * (h - pad * 2);
    parts.push(`${penDown ? 'L' : 'M'}${x.toFixed(1)} ${y.toFixed(1)}`);
    penDown = true;
  });
  return (
    <svg class="sparkline-svg" viewBox={`0 0 ${w} ${h}`} width={w} height={h} role="img" aria-label={label}>
      <path class="sparkline-path" d={parts.join(' ')} />
    </svg>
  );
}

export function TimeSeriesChart({
  id,
  title,
  unit,
  series,
  domain,
  thresholds = [],
  stacked = false,
  hoverTs,
  onHoverTs,
  onZoomRange,
  formatVal,
  minY = 0,
  height = 176,
}: {
  id?: string;
  title: string;
  unit: string;
  series: SeriesDef[];
  domain: [number, number];
  thresholds?: ThresholdLine[];
  stacked?: boolean;
  hoverTs: number | null;
  onHoverTs: (ts: number | null) => void;
  onZoomRange?: (start: number, end: number) => void;
  formatVal?: (v: number) => string;
  minY?: number;
  height?: number;
}) {
  const svgRef = useRef<SVGSVGElement>(null);
  const [dragStartTs, setDragStartTs] = useState<number | null>(null);
  const [dragEndTs, setDragEndTs] = useState<number | null>(null);

  const [tMin, tMax] = domain;
  const tSpan = Math.max(1, tMax - tMin);
  const W = 1040;
  const H = height;
  const padL = 56;
  const padR = 16;
  const padT = 14;
  const padB = 26;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;

  const fmt = formatVal || ((v: number) => `${v.toFixed(v >= 10 ? 1 : 2)}${unit ? ' ' + unit : ''}`);

  // Compute Y maximum with 15% headroom; avoid letting far-above thresholds squash low curves flat.
  let dataMax = minY + 0.001;
  if (stacked && series.length > 0) {
    const sums = new Map<number, number>();
    for (const s of series) {
      for (const p of s.points) {
        if (p.ts < tMin || p.ts > tMax) continue;
        if (p.value != null && Number.isFinite(p.value)) {
          sums.set(p.ts, (sums.get(p.ts) || 0) + Math.max(0, p.value));
        }
      }
    }
    for (const v of sums.values()) {
      if (v > dataMax) dataMax = v;
    }
  } else {
    for (const s of series) {
      for (const p of s.points) {
        if (p.ts < tMin || p.ts > tMax) continue;
        if (p.value != null && Number.isFinite(p.value) && p.value > dataMax) {
          dataMax = p.value;
        }
      }
    }
  }
  let rawMax = dataMax;
  const nearLimit = Math.max(dataMax * 2.5, minY + 1);
  for (const th of thresholds) {
    if (Number.isFinite(th.value) && th.value > rawMax && th.value <= nearLimit) {
      rawMax = th.value;
    }
  }
  const yMin = minY;
  const yMax = Math.max(yMin + 0.1, rawMax * 1.15);
  const ySpan = Math.max(0.001, yMax - yMin);
  const offscreenThresholds = thresholds.filter((th) => Number.isFinite(th.value) && th.value > yMax);

  const xOf = (ts: number) => padL + ((ts - tMin) / tSpan) * plotW;
  const yOf = (v: number) => padT + plotH - ((v - yMin) / ySpan) * plotH;

  // Build paths
  const renderedSeries: Array<{ def: SeriesDef; linePath: string; areaPath?: string }> = [];
  if (stacked && series.length > 0) {
    // Collect sorted timestamps in domain
    const tsSet = new Set<number>();
    for (const s of series) {
      for (const p of s.points) {
        if (p.ts >= tMin && p.ts <= tMax) tsSet.add(p.ts);
      }
    }
    const timestamps = Array.from(tsSet).sort((a, b) => a - b);
    const baseline = new Map<number, number>(timestamps.map((t) => [t, 0]));
    for (const s of series) {
      const lookup = new Map<number, number | null>(s.points.map((p) => [p.ts, p.value]));
      const topPts: Array<{ x: number; y: number }> = [];
      const botPts: Array<{ x: number; y: number }> = [];
      for (const ts of timestamps) {
        const prev = baseline.get(ts) || 0;
        const val = lookup.get(ts);
        const inc = val != null && Number.isFinite(val) ? Math.max(0, val) : 0;
        const next = prev + inc;
        baseline.set(ts, next);
        const x = xOf(ts);
        topPts.push({ x, y: yOf(next) });
        botPts.push({ x, y: yOf(prev) });
      }
      if (topPts.length >= 2) {
        const linePath = topPts.map((pt, i) => `${i === 0 ? 'M' : 'L'}${pt.x.toFixed(1)} ${pt.y.toFixed(1)}`).join(' ');
        const areaPath =
          linePath +
          ' ' +
          botPts
            .slice()
            .reverse()
            .map((pt) => `L${pt.x.toFixed(1)} ${pt.y.toFixed(1)}`)
            .join(' ') +
          ' Z';
        renderedSeries.push({ def: s, linePath, areaPath });
      }
    }
  } else {
    for (const s of series) {
      const segments: Array<Array<{ x: number; y: number }>> = [];
      let current: Array<{ x: number; y: number }> = [];
      for (const p of s.points) {
        if (p.ts < tMin || p.ts > tMax) continue;
        if (p.value == null || !Number.isFinite(p.value)) {
          if (current.length) {
            segments.push(current);
            current = [];
          }
          continue;
        }
        current.push({ x: xOf(p.ts), y: yOf(p.value) });
      }
      if (current.length) segments.push(current);
      const linePath = segments
        .map((seg) =>
          seg.length === 1
            ? `M${seg[0].x.toFixed(1)} ${seg[0].y.toFixed(1)} l0.5 0`
            : seg.map((pt, i) => `${i === 0 ? 'M' : 'L'}${pt.x.toFixed(1)} ${pt.y.toFixed(1)}`).join(' ')
        )
        .join(' ');
      let areaPath: string | undefined;
      if (s.area && segments.length) {
        const bottomY = yOf(yMin).toFixed(1);
        areaPath = segments
          .filter((seg) => seg.length >= 2)
          .map(
            (seg) =>
              seg.map((pt, i) => `${i === 0 ? 'M' : 'L'}${pt.x.toFixed(1)} ${pt.y.toFixed(1)}`).join(' ') +
              ` L${seg[seg.length - 1].x.toFixed(1)} ${bottomY} L${seg[0].x.toFixed(1)} ${bottomY} Z`
          )
          .join(' ');
      }
      if (linePath) {
        renderedSeries.push({ def: s, linePath, areaPath });
      }
    }
  }

  const pointerToTs = (clientX: number): number | null => {
    const svg = svgRef.current;
    if (!svg) return null;
    const rect = svg.getBoundingClientRect();
    if (!rect.width) return null;
    const svgX = ((clientX - rect.left) / rect.width) * W;
    const clampedX = Math.max(padL, Math.min(W - padR, svgX));
    return tMin + ((clampedX - padL) / plotW) * tSpan;
  };

  const handleMove = (e: PointerEvent) => {
    const ts = pointerToTs(e.clientX);
    if (ts !== null) {
      onHoverTs(ts);
      if (dragStartTs !== null) setDragEndTs(ts);
    }
  };

  const handleDown = (e: PointerEvent) => {
    if (!onZoomRange) return;
    const ts = pointerToTs(e.clientX);
    if (ts !== null) {
      setDragStartTs(ts);
      setDragEndTs(ts);
    }
  };

  const handleUp = () => {
    if (dragStartTs !== null && dragEndTs !== null && onZoomRange) {
      const a = Math.min(dragStartTs, dragEndTs);
      const b = Math.max(dragStartTs, dragEndTs);
      if (b - a >= Math.max(30, tSpan * 0.03)) {
        onZoomRange(a, b);
      }
    }
    setDragStartTs(null);
    setDragEndTs(null);
  };

  // Find nearest values at hoverTs
  const hoverItems: Array<{ label: string; colorClass: string; text: string }> = [];
  if (hoverTs !== null && hoverTs >= tMin && hoverTs <= tMax) {
    for (const s of series) {
      let nearest: { ts: number; value: number | null } | null = null;
      let bestDist = Infinity;
      for (const p of s.points) {
        if (p.ts < tMin || p.ts > tMax || p.value == null) continue;
        const d = Math.abs(p.ts - hoverTs);
        if (d < bestDist) {
          bestDist = d;
          nearest = p;
        }
      }
      if (nearest && nearest.value != null) {
        hoverItems.push({ label: s.label, colorClass: s.colorClass, text: fmt(nearest.value) });
      }
    }
  }

  const yTicks = [0, 0.5, 1].map((frac) => {
    const val = yMin + frac * ySpan;
    return { val, y: yOf(val) };
  });
  const xTicks = [0, 0.25, 0.5, 0.75, 1].map((frac) => {
    const ts = tMin + frac * tSpan;
    return { ts, x: xOf(ts), label: fmtAxisTime(ts, tSpan) };
  });

  const hasData = renderedSeries.length > 0;
  const hoverX = hoverTs !== null && hoverTs >= tMin && hoverTs <= tMax ? xOf(hoverTs) : null;
  const zoomRect =
    dragStartTs !== null && dragEndTs !== null
      ? {
          x: xOf(Math.min(dragStartTs, dragEndTs)),
          w: Math.abs(xOf(dragEndTs) - xOf(dragStartTs)),
        }
      : null;

  return (
    <div class="chart-card" id={id}>
      <div class="chart-head">
        <div class="chart-title-row">
          <span class="chart-title">{title}</span>
          {hoverTs !== null && hoverItems.length > 0 ? (
            <span class="chart-readout">
              <span class="mono muted">{fmtTime(hoverTs, tSpan >= 48 * 3600)}</span>
              {hoverItems.map((it) => (
                <span class="chart-readout-item" key={it.label}>
                  <span class={`legend-dot ${it.colorClass}`} />
                  <span>{it.label}</span>
                  <strong class="mono">{it.text}</strong>
                </span>
              ))}
            </span>
          ) : (
            <span class="chart-legend">
              {series.map((s) => (
                <span class="chart-legend-item" key={s.id}>
                  <span class={`legend-dot ${s.colorClass}`} />
                  {s.label}
                </span>
              ))}
              {offscreenThresholds.map((th) => (
                <span class={`chart-threshold-offscreen threshold-${th.tone} mono`} key={`off-${th.label}`}>
                  ↑ {th.label}
                </span>
              ))}
            </span>
          )}
        </div>
      </div>

      {!hasData ? (
        <div class="chart-empty">표시할 시계열 데이터가 없습니다.</div>
      ) : (
        <svg
          ref={svgRef}
          class="chart ts-chart"
          viewBox={`0 0 ${W} ${H}`}
          role="img"
          aria-label={title}
          onPointerMove={handleMove}
          onPointerLeave={() => {
            onHoverTs(null);
            setDragStartTs(null);
            setDragEndTs(null);
          }}
          onPointerDown={handleDown}
          onPointerUp={handleUp}
        >
          {/* Horizontal grid & Y labels */}
          {yTicks.map((t, i) => (
            <g key={i}>
              <line class="chart-grid" x1={padL} y1={t.y.toFixed(1)} x2={W - padR} y2={t.y.toFixed(1)} />
              <text class="chart-axis-text" x={padL - 6} y={(t.y + 3).toFixed(1)} text-anchor="end">
                {t.val >= 100 ? Math.round(t.val) : t.val.toFixed(t.val < 10 ? 1 : 0)}
                {unit ? ` ${unit}` : ''}
              </text>
            </g>
          ))}

          {/* X axis labels */}
          {xTicks.map((t, i) => (
            <text
              key={i}
              class="chart-axis-text"
              x={t.x.toFixed(1)}
              y={H - 6}
              text-anchor={i === 0 ? 'start' : i === xTicks.length - 1 ? 'end' : 'middle'}
            >
              {t.label}
            </text>
          ))}

          {/* Warning / Critical reference dashed lines */}
          {thresholds.map((th) => {
            if (th.value < yMin || th.value > yMax) return null;
            const y = yOf(th.value);
            return (
              <g key={th.label}>
                <line
                  class={`chart-threshold threshold-${th.tone}`}
                  x1={padL}
                  y1={y.toFixed(1)}
                  x2={W - padR}
                  y2={y.toFixed(1)}
                />
                <text class={`chart-threshold-label threshold-${th.tone}`} x={W - padR - 4} y={(y - 4).toFixed(1)} text-anchor="end">
                  {th.label}
                </text>
              </g>
            );
          })}

          {/* Area fills first */}
          {renderedSeries.map(
            (rs) =>
              rs.areaPath && (
                <path key={`a-${rs.def.id}`} class={`chart-area ${rs.def.colorClass}`} d={rs.areaPath} />
              )
          )}

          {/* Lines */}
          {renderedSeries.map((rs) => (
            <path
              key={`l-${rs.def.id}`}
              class={`chart-line ${rs.def.colorClass}${rs.def.dashed ? ' line-dashed' : ''}`}
              d={rs.linePath}
            />
          ))}

          {/* Drag-zoom highlight */}
          {zoomRect && zoomRect.w > 2 && (
            <rect class="chart-zoom-box" x={zoomRect.x.toFixed(1)} y={padT} width={zoomRect.w.toFixed(1)} height={plotH} />
          )}

          {/* Synchronized vertical hover crosshair */}
          {hoverX !== null && (
            <line class="chart-crosshair" x1={hoverX.toFixed(1)} y1={padT} x2={hoverX.toFixed(1)} y2={padT + plotH} />
          )}
        </svg>
      )}
    </div>
  );
}
