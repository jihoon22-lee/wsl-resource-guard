import { useEffect, useLayoutEffect, useRef, useState } from 'preact/hooks';
import { apiGet } from '../api';
import { fmtDuration, fmtGiBFromBytes, fmtGiBFromKiB, fmtPercent, fmtTime } from '../format';
import type { HistoricalUsage, IncidentRow, MomentDetail, RangeDetail } from '../types';
import { StatusNote } from './Ui';

export type Selection = { at: number } | { start: number; end: number };
type Detail = MomentDetail | RangeDetail;

function stamp(at: number) {
  return fmtTime(at, true).slice(0, 5) + ' ' + fmtTime(at);
}

function delta(value?: number | null) {
  if (value == null) return '—';
  if (value === 0) return '0 MiB';
  const magnitude = Math.abs(value);
  return (value > 0 ? '+' : '−') + (magnitude < 1024 ? magnitude + ' KiB' : fmtGiBFromKiB(magnitude));
}

function Stat({ title, value }: { title: string; value: string }) {
  return <div><span>{title}</span><strong class="mono">{value}</strong></div>;
}

function LeadingSession({ detail }: { detail: MomentDetail }) {
  const first = detail.sessions?.[0];
  if (!first || first.rss_kib == null) {
    return <div class="leading-session">{first ? '세션 RSS 미관측' : '기록된 세션 없음'}</div>;
  }
  return (
    <div class="leading-session" aria-label="최대 점유 세션">
      <div>
        <span>세션 RSS 1위 · PID {first.root_pid}</span>
        <strong title={first.project}>{first.project}</strong>
      </div>
      <div class="mono">
        <span>직전 대비 {delta(first.delta_rss_kib)}</span>
        <strong>{fmtGiBFromKiB(first.rss_kib)}</strong>
      </div>
    </div>
  );
}

function Moment({ detail, pin }: { detail: MomentDetail; pin: (at: number) => void }) {
  const [tab, setTab] = useState<'sessions' | 'projects' | 'mcp'>('sessions');
  const m = detail.metrics;
  const host = m?.host_memory;
  const status = m?.host_status;
  const hostLabel = status === 'unavailable' ? 'Windows 미제공'
    : status && status !== 'ok' ? 'Windows 수집 실패' : 'Windows 관측 ' + fmtTime(host?.observed_at);
  const commit = host?.commit_limit_bytes && host.commit_used_bytes != null
    ? fmtPercent(100 * host.commit_used_bytes / host.commit_limit_bytes) : '—';
  const rate = (n?: number | null) => n == null ? '—' : n.toFixed(1);
  const sessions = detail.sessions || [];
  const projects = detail.projects || [];
  const mcp = detail.mcp_groups;
  const labels = { sessions: '세션', projects: '프로젝트', mcp: 'MCP' };
  const usage = (row: HistoricalUsage) => (
    <div class="detail-usage">
      <strong>{row.project}</strong>
      <span class="muted">{row.provider} · PID {row.root_pid}</span>
      <span>CPU {fmtPercent(row.cpu_percent)} · 프로세스 {row.process_count ?? '—'}개</span>
    </div>
  );
  return (
    <>
      <div class="btn-group sample-nav">
        <button class="btn btn-secondary btn-sm" disabled={detail.previous_at == null}
          onClick={() => pin(detail.previous_at!)}>← 앞 표본</button>
        <button class="btn btn-secondary btn-sm" disabled={detail.next_at == null}
          onClick={() => pin(detail.next_at!)}>뒤 표본 →</button>
      </div>
      {detail.status !== 'ok' || !m ? (
        <StatusNote tone="warn" text={detail.status === 'gap' ? '선택 시각에 관측된 표본이 없습니다.' : '이 시점의 원본 이력을 확인할 수 없습니다.'} />
      ) : (
        <>
          <div class="detail-stats">
            <Stat title="WSL 가용 RAM" value={fmtGiBFromKiB(m.mem_available_kib)} />
            <Stat title="Windows 가용 RAM" value={fmtGiBFromBytes(host?.available_bytes, 2)} />
            <Stat title={host?.commit_source === 'estimate' ? '커밋 추정' : '커밋'} value={commit} />
            <Stat title="커밋 최고 · 부팅 후" value={fmtGiBFromBytes(host?.commit_peak_bytes)} />
            <Stat title="PSI some / full" value={fmtPercent(m.psi_some_avg60) + ' / ' + fmtPercent(m.psi_full_avg60)} />
            <Stat title="vmmem 작업 집합" value={fmtGiBFromBytes(m.vmmem_bytes)} />
            <Stat title="Swap 입출력 · MiB/분" value={rate(m.swap_in_mib_per_minute) + ' / ' + rate(m.swap_out_mib_per_minute)} />
            <Stat title="OOM 누적" value={String(m.oom_kills ?? '—')} />
          </div>
          <p class="small muted">{hostLabel} · vmmem 마지막 관측 {fmtTime(m.vmmem_observed_at)}
            {host?.commit_used_bytes != null && !host.commit_source && ' · 커밋 출처 미확인'}
            {host?.commit_source === 'cim' && ' · PowerShell CIM'}</p>
          {!!detail.captures?.length && (
            <label class="capture-pick">사건 전후 고해상도 표본
              <select class="input" value={detail.captures.includes(detail.timestamp!) ? String(detail.timestamp) : ''}
                onChange={(e) => e.currentTarget.value && pin(Number(e.currentTarget.value))}>
                <option value="" disabled>주변 {detail.captures.length}개</option>
                {detail.captures.map((ts) => <option key={ts} value={String(ts)}>{stamp(ts)}</option>)}
              </select>
            </label>
          )}
          {!!detail.reasons?.length && <div class="small detail-reasons">{detail.reasons.join(' · ')}</div>}
          <div class="subtabs" aria-label="당시 메모리 점유">
            {(['sessions', 'projects', 'mcp'] as const).map((key) => (
              <button key={key} class={`subtab${tab === key ? ' is-active' : ''}`}
                aria-pressed={tab === key} onClick={() => setTab(key)}>{labels[key]}</button>
            ))}
          </div>
          {tab === 'mcp' && (
            <div class="small">
              MCP {detail.mcp_count ?? '—'}개 · 프로세스 {detail.mcp_process_count ?? '—'}개 · {fmtGiBFromKiB(detail.mcp_rss_kib)}
              {mcp == null && <p class="muted">개별 MCP 이력이 제공되지 않은 표본입니다.</p>}
              {mcp && detail.mcp_count != null && mcp.length < detail.mcp_count && <p>상위 {mcp.length}개만 보존했습니다.</p>}
            </div>
          )}
          {tab === 'projects' && (
            <div class="table-wrap">
              <table class="data-table"><thead><tr><th>프로젝트</th><th class="num">RSS</th><th class="num">직전 증감</th></tr></thead>
                <tbody>{projects.map((p) => <tr key={p.project}><td>{p.project}</td>
                  <td class="num">{fmtGiBFromKiB(p.rss_kib)}</td><td class="num">{delta(p.delta_rss_kib)}</td></tr>)}</tbody>
              </table>
            </div>
          )}
          {tab !== 'projects' && (tab !== 'mcp' || mcp) && (
            <div class="table-wrap">
              <table class="data-table">
                <thead><tr><th>RSS 순위 · {labels[tab]}</th><th class="num">RSS / Swap</th>
                  {tab === 'sessions' && <th class="num">직전 증감</th>}</tr></thead>
                <tbody>
                  {tab === 'sessions' ? sessions.map((s, i) => (
                    <tr key={i}><td>{usage(s)}
                      <span class="small">MCP {s.mcp_count ?? '—'}개 · {fmtGiBFromKiB(s.mcp_rss_kib)}</span></td>
                      <td class="num">{fmtGiBFromKiB(s.rss_kib)}<br /><span class="muted">{fmtGiBFromKiB(s.swap_kib)}</span></td>
                      <td class="num">{delta(s.delta_rss_kib)}</td></tr>
                  )) : mcp?.map((g) => (
                    <tr key={g.root_pid}><td><strong>{g.root_name}</strong>{usage(g)}<span class="small">세션 PID {g.session_root_pid}</span></td>
                      <td class="num">{fmtGiBFromKiB(g.rss_kib)}<br />{fmtGiBFromKiB(g.swap_kib)}</td></tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          {(tab === 'sessions' ? !sessions.length : tab === 'projects' ? !projects.length : mcp?.length === 0) &&
            <p class="small muted">기록된 항목이 없습니다.</p>}
          {tab === 'sessions' && sessions.some((s) => s.identity_quality !== 'verified') &&
            <p class="small muted">신원을 확정할 수 없는 과거 표본은 세션 간 증감을 계산하지 않습니다.</p>}
          <p class="small muted">관측 시점의 점유량입니다. 공유 메모리가 중복될 수 있으며 장애 원인을 확정하지 않습니다.</p>
        </>
      )}
    </>
  );
}

function Range({ detail, pin }: { detail: RangeDetail; pin: (at: number) => void }) {
  if (!detail.samples) return <StatusNote text="구간에 정기 이력 표본이 없습니다." />;
  return (
    <>
      <p class="small muted">정기 표본 {detail.samples}개 · 관측된 RSS 평균과 최고치 순위입니다. 기간은 첫 관측부터 마지막 관측까지입니다.</p>
      <div class="table-wrap">
        <table class="data-table">
          <thead><tr><th>세션 · 관측 기간</th><th class="num">평균 RSS</th><th class="num">최고 RSS</th></tr></thead>
          <tbody>{detail.sessions.map((s, i) => (
            <tr key={i}>
              <td><div class="detail-usage"><strong>{s.project}</strong>
                <span>{s.provider} · PID {s.root_pid}{s.identity_quality !== 'verified' ? ' · 신원 미확인' : ''}</span>
                <span>{fmtDuration(s.duration_seconds)} · {s.samples}표본</span>
                <button class="btn btn-ghost btn-sm last-observation" onClick={() => pin(s.last_seen)}
                  title={stamp(s.last_seen)}>마지막 관측 {fmtTime(s.last_seen)} ↗</button>
              </div></td>
              <td class="num">{fmtGiBFromKiB(s.mean_rss_kib)}</td>
              <td class="num">{s.peak_at == null || s.peak_rss_kib == null ? fmtGiBFromKiB(s.peak_rss_kib) :
                <button class="btn btn-ghost btn-sm metric-link range-peak"
                  aria-label={`${s.project} 최고 RSS ${fmtGiBFromKiB(s.peak_rss_kib)} 시점 보기 · ${stamp(s.peak_at)}`}
                  onClick={() => pin(s.peak_at!)}>
                  {fmtGiBFromKiB(s.peak_rss_kib)} <small>시점 보기 ↗</small>
                </button>}</td>
            </tr>
          ))}</tbody>
        </table>
      </div>
      {!detail.sessions.length && <p class="small muted">관측된 세션이 없습니다.</p>}
    </>
  );
}

export function HistoryInspector({ selection, pin, close, dismiss, incidents, zoom }: {
  selection: Selection;
  pin: (at: number) => void;
  close: () => void;
  dismiss?: () => void;
  incidents: IncidentRow[];
  zoom: (start: number, end: number) => void;
}) {
  const query = 'at' in selection ? `at=${selection.at}` : `start=${selection.start}&end=${selection.end}`;
  const [result, setResult] = useState<{ query: string; data?: Detail; error?: string } | null>(null);
  const [retry, setRetry] = useState(0);
  const content = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    if (content.current) content.current.scrollTop = 0;
  }, [query]);
  const current = result?.query === query ? result : null;
  const data = current?.data;
  const point = data?.mode === 'moment' ? data : null;
  const start = 'at' in selection ? (point?.timestamp ?? selection.at) : selection.start;
  const end = 'at' in selection ? start : selection.end;
  const matches = incidents.filter((i) => i.opened_at <= end && (i.resolved_at ?? i.observed_at ?? end) >= start);
  useEffect(() => {
    const ctrl = new AbortController();
    apiGet<Detail>('/api/history/detail?' + query, ctrl.signal)
      .then((detail) => {
        if (!ctrl.signal.aborted) setResult({ query, data: detail });
      })
      .catch(() => {
        if (!ctrl.signal.aborted) setResult({ query, error: '시점 이력을 불러오지 못했습니다.' });
      });
    return () => ctrl.abort();
  }, [query, retry]);

  useEffect(() => {
    const step = (event: KeyboardEvent) => {
      if (event.ctrlKey || event.altKey || event.metaKey || (event.target as Element)?.closest?.('input, select, textarea, [role="dialog"]')) return;
      if (event.key === 'Escape') (dismiss ?? close)();
      if (!point || !['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
      const next = event.key === 'ArrowLeft' ? point.previous_at : point.next_at;
      if (next != null) {
        event.preventDefault();
        pin(next);
      }
    };
    window.addEventListener('keydown', step);
    return () => window.removeEventListener('keydown', step);
  }, [point, close, dismiss, pin]);

  return (
    <aside id="history-inspector" class="card history-inspector" aria-label="이력 상세">
      <div class="card-head">
        <strong>{'at' in selection ? '시점 고정' : '선택 구간'}</strong>
        <div class="btn-group">
          {dismiss && <button class="btn btn-ghost btn-sm" onClick={dismiss} title="확대를 유지하고 상세만 닫기">닫기</button>}
          <button class="btn btn-secondary btn-sm" onClick={close}>실시간 복귀</button>
        </div>
      </div>
      <div class="inspector-content" ref={content}>
        <div class="readout-stamp" aria-live="polite">
          <strong class="mono">{stamp(start)}{start !== end && ' → ' + stamp(end)}</strong>
          {point?.source && <span class="small muted">{{ history: '정기 표본', recent: '최근 표본', incident: '사건 전후 표본' }[point.source]}</span>}
        </div>
        {point?.status === 'ok' && <LeadingSession detail={point} />}
        {'at' in selection && point?.timestamp != null && Math.abs(selection.at - point.timestamp) >= 1 &&
          <span class="small muted">요청 {fmtTime(selection.at)}에서 가장 가까운 관측입니다.</span>}
        {'start' in selection && <button class="btn btn-secondary btn-sm" onClick={() => zoom(start, end)}>선택 구간 확대</button>}
        {!current && <StatusNote text="이력을 조회하고 있습니다…" />}
        {current?.error && <div><StatusNote tone="warn" text={current.error} />
          <button class="btn btn-secondary btn-sm" onClick={() => { setResult(null); setRetry(retry + 1); }}>다시 시도</button></div>}
        {data?.truncated && <StatusNote tone="warn" text="표시 한도를 초과해 일부 항목만 포함합니다." />}
        {data?.mode === 'moment' && <Moment detail={data} pin={pin} />}
        {data?.mode === 'range' && <Range detail={data} pin={pin} />}
        {!!matches.length && (
          <section>
            <h3 class="sub-heading">이 시간대의 사건</h3>
            {matches.map((inc) => <a class="compact-row small" key={inc.id}
              href={`#incident?id=${encodeURIComponent(inc.id)}`}>{inc.reason} ↗</a>)}
          </section>
        )}
      </div>
    </aside>
  );
}
