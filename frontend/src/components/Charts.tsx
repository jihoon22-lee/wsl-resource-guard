import { usePlotWidth } from './usePlotWidth';
import { nearestPoint, plotPaths, type PlotPoint } from '../chartMath';
import { useMemo, useRef, useState } from 'preact/hooks';
import { fmtAxisTime, fmtTime } from '../format';

export interface SeriesDef {
  id: string;
  label: string;
  colorClass: string;
  points: PlotPoint[];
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
  onPin,
  pinnedTs,
  selectedRange,
  markers = [],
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
  onPin?: (ts: number) => void;
  pinnedTs?: number | null;
  selectedRange?: [number, number] | null;
  markers?: Array<{ ts: number; title: string; tone: string }>;
  onZoomRange?: (start: number, end: number) => void;
  formatVal?: (v: number) => string;
  minY?: number;
  height?: number;
}) {
  const svgRef = useRef<SVGSVGElement>(null);
  const [dragStartTs, setDragStartTs] = useState<number | null>(null);
  const markerAt = useRef<number | null>(null);
  const [dragEndTs, setDragEndTs] = useState<number | null>(null);

  const [tMin, tMax] = domain;
  const tSpan = Math.max(1, tMax - tMin);
  const [cardRef, W] = usePlotWidth();
  const H = height;
  const padL = 65;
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
        const upper = p.high ?? p.value;
        if (upper != null && Number.isFinite(upper) && upper > dataMax) {
          dataMax = upper;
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

  const renderedSeries = useMemo(() => {
    const baseline = stacked ? new Map<number, number>() : null;
    return series.map((def) => ({
      def, ...plotPaths(def.points, domain, xOf, yOf, !!def.area, baseline, yMin),
    })).filter((s) => s.linePath);
  }, [series, stacked, tMin, tMax, plotW, plotH, yMin, yMax]);

  const pointerToTs = (clientX: number): number | null => {
    const svg = svgRef.current;
    if (!svg) return null;
    const transform = svg.getScreenCTM();
    if (!transform?.a) return null;
    const svgX = (clientX - transform.e) / transform.a;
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
    if ((!onPin && !onZoomRange) || !e.isPrimary || e.button !== 0) return;
    const marker = (e.target as Element).closest('[data-event-at]');
    markerAt.current = marker ? Number(marker.getAttribute('data-event-at')) : null;
    svgRef.current?.setPointerCapture(e.pointerId);
    const ts = pointerToTs(e.clientX);
    if (ts !== null) {
      setDragStartTs(ts);
      setDragEndTs(ts);
    }
  };

  const endDrag = () => {
    setDragStartTs(null);
    setDragEndTs(null);
  };

  const handleUp = (e: PointerEvent) => {
    if (dragStartTs == null || !e.isPrimary) return;
    const ts = pointerToTs(e.clientX) ?? dragStartTs;
    const a = Math.min(dragStartTs, ts);
    const b = Math.max(dragStartTs, ts);
    endDrag();
    if (onZoomRange && b - a >= Math.max(5, (tSpan * 8) / plotW)) {
      onZoomRange(a, b);
    } else if (onPin && markerAt.current != null) {
      onPin(markerAt.current);
    } else if (onPin && svgRef.current) {
      const transform = svgRef.current.getScreenCTM();
      if (!transform?.d) return;
      const clickY = (e.clientY - transform.f) / transform.d;
      let distance = Infinity;
      let selected = ts;
      for (const s of series) {
        const point = nearestPoint(s.points, ts, tMin, tMax);
        if (!point || point.value == null) continue;
        const d = Math.abs(yOf(point.value) - clickY);
        if (d < distance) {
          distance = d;
          selected = point.ts;
        }
      }
      onPin(selected);
    }
    if (onPin && window.matchMedia('(max-width: 980px)').matches) {
      requestAnimationFrame(() => cardRef.current?.scrollIntoView({ block: 'start' }));
    }
  };

  const cursor = hoverTs ?? pinnedTs ?? null;
  const hoverItems: Array<{ label: string; colorClass: string; text: string }> = [];
  if (cursor !== null && cursor >= tMin && cursor <= tMax) {
    for (const s of series) {
      const nearest = nearestPoint(s.points, cursor, tMin, tMax);
      const kind = nearest?.aggregation;
      const label = kind === 'min' ? '구간 최저 ' : kind === 'max' ? '구간 최고 ' : '';
      const stamp = nearest && (kind || Math.abs(nearest.ts - cursor) >= 1) ? ' (' + fmtTime(nearest.ts) + ')' : '';
      hoverItems.push({ label: s.label, colorClass: s.colorClass,
        text: nearest?.value != null ? label + fmt(nearest.value) + stamp : '미관측' });
    }
  }

  const yTicks = [0, 0.5, 1].map((frac) => {
    const val = yMin + frac * ySpan;
    return { val, y: yOf(val) };
  });
  const xTicks = (W < 550 ? [0, 0.5, 1] : [0, 0.25, 0.5, 0.75, 1]).map((frac) => {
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
      : selectedRange ? { x: xOf(selectedRange[0]), w: xOf(selectedRange[1]) - xOf(selectedRange[0]) } : null;

  return (
    <div class="chart-card" ref={cardRef} id={id}>
      <div class="chart-head">
        <div class="chart-title-row">
          <span class="chart-title">{title}</span>
          {cursor !== null && hoverItems.length > 0 ? (
            <span class="chart-readout">
              <span class="mono muted">{hoverTs == null ? '고정 ' : '커서 '}{fmtTime(cursor, tSpan >= 48 * 3600)}</span>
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
          onPointerLeave={() => onHoverTs(null)}
          onPointerCancel={endDrag}
          onLostPointerCapture={endDrag}
          tabIndex={onPin ? 0 : undefined}
          onKeyDown={(e) => {
            if (onPin && (e.key === 'Enter' || e.key === ' ')) {
              e.preventDefault();
              onPin(cursor ?? tMax);
            }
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
              </g>
            );
          })}

          {renderedSeries.map((rs) => rs.bandPath && (
            <path key={rs.def.id} class={`chart-area chart-band ${rs.def.colorClass}`} d={rs.bandPath} />
          ))}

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

          {markers.filter((m) => m.ts >= tMin && m.ts <= tMax).map((m, i) => (
            <g data-event-at={m.ts} class={`chart-event tone-${m.tone}`} key={m.ts + '-' + i}>
              <title>{m.title}</title>
              <line x1={xOf(m.ts)} y1={padT} x2={xOf(m.ts)} y2={padT+plotH} />
              <circle cx={xOf(m.ts)} cy={padT} r="3" />
            </g>
          ))}
          {pinnedTs != null && pinnedTs >= tMin && pinnedTs <= tMax && (
            <line class="chart-pin" x1={xOf(pinnedTs)} x2={xOf(pinnedTs)} y1={padT} y2={padT + plotH} />
          )}

          {/* Drag-zoom highlight */}
          {zoomRect && zoomRect.w > 2 && (
            <rect class="chart-zoom-box" x={zoomRect.x.toFixed(1)} y={padT} width={zoomRect.w.toFixed(1)} height={plotH} />
          )}

          {/* Synchronized vertical hover crosshair */}
          {hoverX !== null && (
            <line class="chart-crosshair" x1={hoverX.toFixed(1)} y1={padT} x2={hoverX.toFixed(1)} y2={padT + plotH} />
          )}
          {/* Draw the threshold labels last so the data and cursor never cover the text. */}
          {thresholds.filter((th) => th.value >= yMin && th.value <= yMax).map((th) => (
            <text class={`chart-threshold-label threshold-${th.tone}`} key={th.label}
              x={W - padR - 4} y={(yOf(th.value) - 4).toFixed(1)} text-anchor="end">
              {th.label}
            </text>
          ))}
        </svg>
      )}
    </div>
  );
}
