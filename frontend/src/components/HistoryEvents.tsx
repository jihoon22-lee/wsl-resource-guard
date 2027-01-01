import { useState } from 'preact/hooks';
import { fmtPercent, fmtTime } from '../format';
import type { HistorySample, IncidentRow } from '../types';

const LABELS: Record<string, string> = {
  memory: '메모리', disk: '디스크', host: 'Windows', oom: 'OOM', psi: 'PSI',
  swap: 'Swap', mcp: 'MCP', service: '서비스', session: '세션', other: '기타',
};

export function markersFor(samples: HistorySample[], incidents: IncidentRow[], domain: [number, number]) {
  const markers: Array<{ ts: number; title: string; tone: string; id?: string }> = [];
  let active = new Set<string>();
  for (const sample of samples) {
    if (sample.gap_before) active.clear();
    for (const e of sample.events ?? []) {
      if (active.has(e.kind) && e.kind !== 'oom') continue;
      const count = e.increase ? ` +${e.increase}` : '';
      markers.push({ ts: e.at, title: (LABELS[e.kind] || '기타') + count, tone: e.kind === 'oom' ? 'crit' : 'warn' });
    }
    active = new Set((sample.events ?? []).map((e) => e.kind));
  }
  for (const inc of incidents) {
    markers.push({ ts: inc.opened_at, title: inc.reason, id: inc.id,
      tone: inc.severity === 'critical' ? 'crit' : 'warn' });
  }
  return markers.filter((e) => e.ts >= domain[0] && e.ts <= domain[1]).sort((a, b) => b.ts - a.ts);
}

export function EventStrip({ markers, pin }: { markers: ReturnType<typeof markersFor>; pin: (at: number) => void }) {
  if (!markers.length) return null;
  return (
    <section class="event-strip" aria-label="관측 이벤트와 사건">
      <span class="small muted">이벤트</span>
      <div class="event-list">
        {markers.map((e, i) => (
          <button key={i} class={`event-chip tone-${e.tone}`} title={e.title}
            onClick={() => pin(e.ts)}>
            <span class="mono">{fmtTime(e.ts, true)}</span>
            <strong>{e.title}</strong>
          </button>
        ))}
      </div>
    </section>
  );
}

interface Hour {
  hour: number;
  at: number;
  pressure?: number;
  starts: number;
}

export function HourMap({ samples, incidents, pin, countsAvailable }: {
  countsAvailable: boolean;
  samples: HistorySample[];
  incidents: IncidentRow[];
  pin: (at: number) => void;
}) {
  const [alerts, setAlerts] = useState(false);
  if (samples.length < 2) return null;
  const begin = samples[0].bucket_start ?? samples[0].timestamp;
  const end = samples[samples.length - 1].timestamp;
  const days = new Map<string, Array<Hour | undefined>>();
  function get(at: number) {
    const local = new Date(at * 1000);
    const key = fmtTime(at, true).slice(0, 5);
    const hour = local.getHours();
    if (!days.has(key)) days.set(key, Array(24).fill(undefined));
    const row = days.get(key)!;
    if (!row[hour]) row[hour] = { at, hour, starts: 0 };
    return row[hour]!;
  }
  for (let at = begin; at < end; at += 86400) {
    days.set(fmtTime(at, true).slice(0, 5), Array(24).fill(undefined));
  }
  for (const sample of samples) {
    const at = sample.bounds?.psi_some_avg60?.max_at ?? sample.timestamp;
    const cell = get(at);
    const psi = sample.metrics.psi_some_avg60;
    if (psi != null && (cell.pressure == null || psi > cell.pressure)) {
      cell.at = at;
      cell.pressure = psi;
    }
  }
  for (const inc of incidents) {
    if (inc.opened_at < begin || inc.opened_at > end) continue;
    const cell = get(inc.opened_at);
    cell.starts++;
    if (alerts) cell.at = inc.opened_at;
  }
  const max = Math.max(1, ...[...days.values()].flat().map((c) => (alerts ? c?.starts : c?.pressure) ?? 0));
  return (
    <section id="history-heatmap" class="card">
      <div class="card-head">
        <h2>시간대별 기록</h2>
        <div class="btn-group">
          {['메모리 압력', '경보 발생'].map((label, i) => (
            <button class={`btn btn-sm ${alerts === !!i ? 'btn-primary' : 'btn-secondary'}`} key={label}
              disabled={!!i && !countsAvailable}
              aria-pressed={alerts === !!i} onClick={() => setAlerts(!!i)}>{label}</button>
          ))}
        </div>
      </div>
      <div class="hour-wrap"><table class="hour-grid" aria-label={alerts ? '시간당 새 사건 수' : '시간당 최고 PSI some'}>
        <thead><tr><th scope="col">시각</th>
          {Array.from({ length: 24 }, (_, hour) => <th key={hour} scope="col">{hour % 3 === 0 ? hour : ''}</th>)}
        </tr></thead>
        <tbody>{[...days].map(([day, row]) => (
          <tr key={day}><th scope="row">{day}</th>
            {row.map((cell, hour) => {
              const value = alerts ? (countsAvailable ? cell?.starts : undefined) : cell?.pressure;
              const text = `${day} ${hour}시 · ${value == null ? '미관측' : alerts ? value + '건' : fmtPercent(value)}`;
              return <td key={hour}><button type="button" title={text} aria-label={text}
                class={value == null ? 'missing' : 'level-' + Math.ceil((value / max) * 5)}
                disabled={!cell || value == null} onClick={() => cell && pin(cell.at)}>
                <span aria-hidden="true">{String(hour).padStart(2, '0')}</span>
              </button></td>;
            })}
          </tr>
        ))}</tbody>
      </table></div>
      <div class="hour-key small muted">
        <span>{alerts ? '보존된 사건의 발생 시각 기준' : 'PSI some 시간별 최고치'} · 점선은 미관측</span>
        <span>0 <i class="level-1" /><i class="level-2" /><i class="level-3" /><i class="level-4" /><i class="level-5" />
          {alerts ? max + '건' : fmtPercent(max)}</span>
      </div>
    </section>
  );
}
