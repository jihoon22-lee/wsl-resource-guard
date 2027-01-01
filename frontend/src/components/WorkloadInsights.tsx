import { usePlotWidth } from './usePlotWidth';
import { fmtDuration, fmtGiBFromKiB, fmtPercent, fmtRelative } from '../format';
import { tiles, type Usage } from '../treemap';
import type { MonitorData, ProcessTrend, TrendKey } from '../types';
import { Badge } from './Ui';

export function Distribution({ entries, filter }: { entries: Usage[]; filter: (query: string) => void }) {
  const [container, width] = usePlotWidth();
  const height = width < 600 ? 220 : 152;
  const list = entries.filter((e) => e.rss > 0).sort((a, b) => b.rss - a.rss);
  const total = list.reduce((acc, e) => acc + e.rss, 0);
  if (list.length > 24) {
    const rss = list.splice(23).reduce((acc, e) => acc + e.rss, 0);
    list.push({ id: 'other-group', label: '나머지', rss, filter: '' });
  }
  return (
    <div ref={container} class="distribution">
      {total > 0 && <section class="card">
        <div class="card-head">
          <h2>메모리 분포 <span class="muted small">RSS 합계 {fmtGiBFromKiB(total)}</span></h2>
          <span class="muted small">면적은 RSS 비중 · 항목을 선택해 필터링</span>
        </div>
        <svg viewBox={`0 0 ${width} ${height}`} aria-label="메모리 분포 트리맵">
          {tiles(list, width, height).map((tile, i) => {
            const text = `${tile.label} · ${fmtGiBFromKiB(tile.rss)} · ${fmtPercent(tile.rss / total * 100)}`;
            const fit = Math.floor((tile.width - 16) / 13);
            const label = tile.label.length <= fit ? tile.label : tile.label.slice(0, Math.max(1, fit - 1)) + '…';
            const activate = () => { if (tile.filter) filter(tile.filter); };
            return (
              <g key={tile.id} aria-label={text} role={tile.filter ? 'button' : 'img'} tabIndex={tile.filter ? 0 : undefined}
                onClick={activate} onKeyDown={(e) => {
                  if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); activate(); }
                }}>
                <title>{text}</title>
                <rect x={tile.x + 1} y={tile.y + 1} width={Math.max(0, tile.width - 2)}
                  height={Math.max(0, tile.height - 2)} rx="5" class={`chart-area s-${i % 8}`} />
                {fit >= 2 && tile.height >= 27 &&
                  <text x={tile.x + 8} y={tile.y + 19}>{label}</text>}
                {tile.width >= 96 && tile.height >= 47 &&
                  <text x={tile.x + 8} y={tile.y + 37} class="mono">{fmtGiBFromKiB(tile.rss)}</text>}
              </g>
            );
          })}
        </svg>
      </section>}
    </div>
  );
}

const TREND_NAMES: Record<TrendKey, string> = {
  rss_kib: 'RSS', cpu_percent: 'CPU', children: '하위 프로세스', mcp: 'MCP 그룹',
  mcp_processes: 'MCP 프로세스', fds: '열린 FD',
};

function Reading({ row, field }: { row: ProcessTrend; field: TrendKey }) {
  const format = (v: number | null) => field === 'rss_kib' ? fmtGiBFromKiB(v)
    : field === 'cpu_percent' ? fmtPercent(v) : (v ?? '—');
  return <td class={`num mono ${row.findings.includes(field) ? 'text-warn' : ''}`}>
    {format(row.first[field])} → {format(row.last[field])}
  </td>;
}

export function ProcessDiagnostics({ monitor }: { monitor: MonitorData }) {
  const data = monitor.process_trends;
  if (!data) return null;
  const sessions = monitor.sessions.flatMap((s) => {
    const trend = data.sessions[s.identity?.id ?? s.session_id ?? ''];
    return trend ? [{ s, trend }] : [];
  });
  const flagged = sessions.filter((row) => row.trend.findings.length);
  const stale = Date.now() / 1000 - data.observed_at > Math.max(90, monitor.stale_after_seconds ?? 90);
  if (!sessions.length && !data.residual.length) return null;
  return (
    <details class="card process-trends">
      <summary>세션 추세 · 잔존 프로세스 <Badge tone="info">관찰 전용</Badge>{' '}
        {stale ? <Badge tone="warn">마지막 관측</Badge> :
          (!!flagged.length || !!data.residual.length) && <Badge tone="warn">지속 증가 {flagged.length} · 잔존 후보 {data.residual.length}그룹</Badge>}
      </summary>
      <p class="muted small">최대 1시간의 첫 값과 최근 값 · {fmtRelative(data.observed_at)} · FD는 상위 12개 세션 루트만 확인합니다.</p>
      {flagged.map(({ s, trend }) => (
        <div key={s.root_pid} class="small text-warn">{s.provider} PID {s.root_pid} · {fmtDuration(data.observed_at - trend.since)} 동안
          {' '}{trend.findings.map((k) => TREND_NAMES[k]).join(', ')} 지속 증가</div>
      ))}
      {data.residual.map((g) => (
        <div class="small" key={g.name}>{g.name} {g.count}개 · 부모 종료 후 {fmtDuration(g.idle_seconds)} 이상 CPU 사용 변화 없음</div>
      ))}
      <div class="table-wrap">
        <table class="data-table">
          <thead><tr><th>세션</th><th>관측 기간</th>
            {Object.values(TREND_NAMES).map((label) => <th class="num" key={label}>{label}</th>)}
            <th>하위 생성 / 종료</th>
          </tr></thead>
          <tbody>{sessions.map(({ s, trend }) => (
            <tr key={s.root_pid}><td>{s.provider} · {s.root_pid}</td>
              <td>{fmtDuration(data.observed_at - trend.since)} · {trend.samples}회</td>
              {(Object.keys(TREND_NAMES) as TrendKey[]).map((k) => <Reading key={k} row={trend} field={k} />)}
              <td class="num">{trend.started} / {trend.exited}</td></tr>
          ))}</tbody>
        </table>
      </div>
      <p class="muted small">증가 신호는 점검 후보입니다. 이 관측으로 알림을 보내거나 프로세스를 종료하지 않습니다.</p>
    </details>
  );
}
