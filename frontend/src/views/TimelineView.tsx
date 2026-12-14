import { useEffect, useState } from 'preact/hooks';
import { apiPost } from '../api';
import { GaugeBar, TimeSeriesChart, type SeriesDef } from '../components/Charts';
import { Badge, EmptyState, StatusNote } from '../components/Ui';
import { fmtDuration, fmtGiBFromKiB, fmtTime, KIB_PER_GIB, severityLabel } from '../format';
import { currentRoute, navigate } from '../router';
import {
  attributionData,
  auditData,
  historyData,
  historyRange,
  incidentsData,
  loadTimelineData,
  monitorData,
  showNotice,
} from '../store';

type TimelineTab = 'charts' | 'incidents' | 'audit';
const RANGES = [
  ['1h', '1시간'],
  ['3h', '3시간'],
  ['12h', '12시간'],
  ['24h', '24시간'],
  ['7d', '7일'],
  ['14d', '14일'],
];
const ATTR_COLORS = ['s-0', 's-1', 's-2', 's-3', 's-4', 's-5'];

export function TimelineView() {
  const paramTab = currentRoute.value.params.tab as TimelineTab | undefined;
  const [tab, setTab] = useState<TimelineTab>(
    paramTab && ['charts', 'incidents', 'audit'].includes(paramTab) ? paramTab : 'charts'
  );
  const [hoverTs, setHoverTs] = useState<number | null>(null);
  const [zoomRange, setZoomRange] = useState<[number, number] | null>(null);
  const [showHostGpu, setShowHostGpu] = useState<boolean>(true);
  const [busyInc, setBusyInc] = useState<string | null>(null);

  useEffect(() => {
    if (paramTab && ['charts', 'incidents', 'audit'].includes(paramTab)) {
      setTab(paramTab);
    }
  }, [paramTab]);

  useEffect(() => {
    void loadTimelineData(historyRange.value);
  }, []);

  const switchTab = (next: TimelineTab) => {
    setTab(next);
    navigate('timeline', { tab: next });
  };

  const changeRange = (r: string) => {
    setZoomRange(null);
    setHoverTs(null);
    void loadTimelineData(r);
  };

  const decideIncident = async (id: string, choice: 'acknowledge' | 'defer' | 'resume', minutes?: number) => {
    setBusyInc(id);
    try {
      const res = await apiPost<{ message: string }>(`/api/incidents/${encodeURIComponent(id)}/decision`, {
        choice,
        minutes,
      });
      showNotice(res.message, 'ok');
      await loadTimelineData(historyRange.value);
    } catch (err) {
      showNotice(err instanceof Error ? err.message : '사건 대응 저장 실패', 'crit');
    } finally {
      setBusyInc(null);
    }
  };

  const samples = historyData.value;
  const attr = attributionData.value;
  const incStore = incidentsData.value;
  const audits = auditData.value;
  const thresholds = monitorData.value?.thresholds || {};

  // Compute exact shared X-axis domain across ALL charts (fixes audit bug #9 alignment!)
  const allTimestamps = [
    ...samples.map((s) => s.timestamp),
    ...((attr?.rows || []).map((r) => r.timestamp)),
  ].filter((t) => Number.isFinite(t));

  const fullDomain: [number, number] =
    allTimestamps.length >= 2
      ? [Math.min(...allTimestamps), Math.max(...allTimestamps)]
      : [Date.now() / 1000 - 10800, Date.now() / 1000];
  const domain: [number, number] = zoomRange || fullDomain;

  const hasHostHistory = samples.some((s) => s.metrics?.host_memory?.available_bytes != null);
  const hasGpuHistory = samples.some(
    (s) =>
      s.metrics?.gpu_summary?.util_percent != null ||
      s.metrics?.gpu_summary?.utilization_percent != null ||
      s.metrics?.gpu_summary?.vram_used_mib != null ||
      s.metrics?.gpu_summary?.used_bytes != null
  );

  const ramSeries: SeriesDef[] = [
    {
      id: 'wsl-ram',
      label: 'WSL 가용 RAM',
      colorClass: 's-0',
      area: true,
      points: samples.map((s) => ({
        ts: s.timestamp,
        value: s.metrics?.mem_available_kib != null ? s.metrics.mem_available_kib / KIB_PER_GIB : null,
      })),
    },
  ];
  if (showHostGpu && hasHostHistory) {
    ramSeries.push({
      id: 'host-ram',
      label: 'Windows 가용 RAM',
      colorClass: 's-2',
      dashed: true,
      points: samples.map((s) => ({
        ts: s.timestamp,
        value:
          s.metrics?.host_memory?.available_bytes != null
            ? s.metrics.host_memory.available_bytes / 1024 ** 3
            : null,
      })),
    });
  }

  const psiSeries: SeriesDef[] = [
    {
      id: 'psi-some',
      label: 'PSI some (60s)',
      colorClass: 's-1',
      area: true,
      points: samples.map((s) => ({ ts: s.timestamp, value: s.metrics?.psi_some_avg60 ?? null })),
    },
    {
      id: 'psi-full',
      label: 'PSI full (60s)',
      colorClass: 's-3',
      points: samples.map((s) => ({ ts: s.timestamp, value: s.metrics?.psi_full_avg60 ?? null })),
    },
  ];

  const swapSeries: SeriesDef[] = [
    {
      id: 'swap-used',
      label: 'Swap 사용량',
      colorClass: 's-4',
      area: true,
      points: samples.map((s) => {
        const tot = s.metrics?.swap_total_kib;
        const free = s.metrics?.swap_free_kib;
        return {
          ts: s.timestamp,
          value: tot != null && free != null ? Math.max(0, tot - free) / KIB_PER_GIB : null,
        };
      }),
    },
  ];

  const gpuSeries: SeriesDef[] = hasGpuHistory
    ? [
        {
          id: 'gpu-util',
          label: 'GPU 사용률 (%)',
          colorClass: 's-5',
          area: true,
          points: samples.map((s) => ({
            ts: s.timestamp,
            value: s.metrics?.gpu_summary?.util_percent ?? s.metrics?.gpu_summary?.utilization_percent ?? null,
          })),
        },
      ]
    : [];

  const attrSeries: SeriesDef[] = (attr?.keys || []).slice(0, 6).map((key, idx) => ({
    id: `attr-${key}`,
    label: key,
    colorClass: ATTR_COLORS[idx % ATTR_COLORS.length],
    points: (attr?.rows || []).map((r) => ({
      ts: r.timestamp,
      value: typeof r.projects?.[key] === 'number' ? r.projects[key] / KIB_PER_GIB : 0,
    })),
  }));

  const incidents = incStore?.incidents || [];
  const activeIncidents = incidents.filter((i) => i.state !== 'resolved');
  const resolvedIncidents = incidents.filter((i) => i.state === 'resolved');
  const reasons7d = incStore?.reasons_7d || [];
  const causeCount = (r: { episodes?: number; count?: number }) => r.episodes ?? r.count ?? 0;
  const topCause = reasons7d[0];
  const maxCauseSec = Math.max(1, ...reasons7d.map((r) => r.total_seconds || 1));

  return (
    <div id="view-timeline" class="view-stack">
      <div class="view-header">
        <div>
          <h1>타임라인 · 사건</h1>
          <p class="muted">자원 추이 그래프(드래그 확대·동기화 크로스헤어)와 통합 사건 이력, 감사 로그를 확인합니다.</p>
        </div>
      </div>

      <div class="subtabs" role="tablist">
        <button
          type="button"
          role="tab"
          aria-selected={tab === 'charts'}
          class={`subtab${tab === 'charts' ? ' is-active' : ''}`}
          onClick={() => switchTab('charts')}
        >
          시계열 그래프
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={tab === 'incidents'}
          class={`subtab${tab === 'incidents' ? ' is-active' : ''}`}
          onClick={() => switchTab('incidents')}
        >
          사건·경보 {activeIncidents.length > 0 ? `(${activeIncidents.length})` : ''}
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={tab === 'audit'}
          class={`subtab${tab === 'audit' ? ' is-active' : ''}`}
          onClick={() => switchTab('audit')}
        >
          감사 기록 ({audits.length})
        </button>
      </div>

      {tab === 'charts' && (
        <div class="view-stack">
          <div class="chart-controls">
            <div class="btn-group" role="group" aria-label="조회 기간">
              {RANGES.map(([key, label]) => (
                <button
                  key={key}
                  type="button"
                  class={`btn btn-sm ${historyRange.value === key ? 'btn-primary' : 'btn-secondary'}`}
                  onClick={() => changeRange(key)}
                >
                  {label}
                </button>
              ))}
            </div>
            <div class="btn-group">
              {(hasHostHistory || hasGpuHistory) && (
                <button
                  type="button"
                  class={`btn btn-sm ${showHostGpu ? 'btn-secondary' : 'btn-ghost'}`}
                  onClick={() => setShowHostGpu(!showHostGpu)}
                >
                  {showHostGpu ? '호스트/GPU 겹쳐보기 켜짐' : '호스트/GPU 겹쳐보기'}
                </button>
              )}
              {zoomRange && (
                <button type="button" class="btn btn-sm btn-secondary" onClick={() => setZoomRange(null)}>
                  확대 초기화
                </button>
              )}
            </div>
          </div>

          <TimeSeriesChart
            id="chart-ram"
            title="가용 RAM 추이 (드래그하여 구간 확대)"
            unit="GiB"
            series={ramSeries}
            domain={domain}
            thresholds={[
              ...(thresholds.warning_available_gib
                ? [{ value: thresholds.warning_available_gib, label: `Warning ${thresholds.warning_available_gib} GiB`, tone: 'warn' as const }]
                : []),
              ...(thresholds.critical_available_gib
                ? [{ value: thresholds.critical_available_gib, label: `Critical ${thresholds.critical_available_gib} GiB`, tone: 'crit' as const }]
                : []),
            ]}
            hoverTs={hoverTs}
            onHoverTs={setHoverTs}
            onZoomRange={(a, b) => setZoomRange([a, b])}
            formatVal={(v) => `${v.toFixed(2)} GiB`}
          />

          <TimeSeriesChart
            id="chart-psi"
            title="메모리 압력 (PSI 60초 평균)"
            unit="%"
            series={psiSeries}
            domain={domain}
            thresholds={[
              ...(thresholds.warning_psi_some_avg60
                ? [{ value: thresholds.warning_psi_some_avg60, label: `Warning ${thresholds.warning_psi_some_avg60}%`, tone: 'warn' as const }]
                : []),
              ...(thresholds.critical_psi_full_avg60
                ? [{ value: thresholds.critical_psi_full_avg60, label: `Critical ${thresholds.critical_psi_full_avg60}%`, tone: 'crit' as const }]
                : []),
            ]}
            hoverTs={hoverTs}
            onHoverTs={setHoverTs}
            onZoomRange={(a, b) => setZoomRange([a, b])}
            formatVal={(v) => `${v.toFixed(2)}%`}
          />

          <TimeSeriesChart
            id="chart-swap"
            title="Swap 사용량"
            unit="GiB"
            series={swapSeries}
            domain={domain}
            hoverTs={hoverTs}
            onHoverTs={setHoverTs}
            onZoomRange={(a, b) => setZoomRange([a, b])}
            formatVal={(v) => `${v.toFixed(2)} GiB`}
          />

          {showHostGpu && hasGpuHistory && (
            <TimeSeriesChart
              id="chart-gpu"
              title="GPU 사용률"
              unit="%"
              series={gpuSeries}
              domain={domain}
              hoverTs={hoverTs}
              onHoverTs={setHoverTs}
              onZoomRange={(a, b) => setZoomRange([a, b])}
              formatVal={(v) => `${v.toFixed(0)}%`}
            />
          )}

          {attrSeries.length > 0 && (
            <TimeSeriesChart
              id="chart-attribution"
              title="프로젝트별 메모리 점유 (동일 시간축 정렬)"
              unit="GiB"
              series={attrSeries}
              domain={domain}
              stacked
              hoverTs={hoverTs}
              onHoverTs={setHoverTs}
              onZoomRange={(a, b) => setZoomRange([a, b])}
              formatVal={(v) => `${v.toFixed(2)} GiB`}
            />
          )}

          {/* Compact recent samples table — omits repetitive "· 수집 정상" on normal rows (fixes audit bug #9) */}
          {samples.length > 0 && (
            <section class="card">
              <div class="card-head">
                <h2>최근 샘플 ({Math.min(20, samples.length)}건)</h2>
              </div>
              <div class="table-wrap">
                <table class="data-table">
                  <thead>
                    <tr>
                      <th>시각</th>
                      <th>상태</th>
                      <th class="num">가용 RAM</th>
                      <th class="num">PSI some/full</th>
                      <th>사유</th>
                    </tr>
                  </thead>
                  <tbody>
                    {samples
                      .slice(-20)
                      .reverse()
                      .map((s) => (
                        <tr key={s.timestamp}>
                          <td class="mono small">{fmtTime(s.timestamp, true)}</td>
                          <td><Badge tone={s.severity}>{severityLabel(s.severity)}</Badge></td>
                          <td class="num mono">{fmtGiBFromKiB(s.metrics?.mem_available_kib, 2)}</td>
                          <td class="num mono">
                            {s.metrics?.psi_some_avg60 != null ? `${s.metrics.psi_some_avg60.toFixed(1)}%` : '—'} /{' '}
                            {s.metrics?.psi_full_avg60 != null ? `${s.metrics.psi_full_avg60.toFixed(1)}%` : '—'}
                          </td>
                          <td class="small">
                            {s.reasons && s.reasons.length > 0 ? s.reasons.join(' · ') : <span class="muted">—</span>}
                          </td>
                        </tr>
                      ))}
                  </tbody>
                </table>
              </div>
            </section>
          )}
        </div>
      )}

      {tab === 'incidents' && (
        <div class="view-stack">
          {/* Clean 3-stat strip (fixes audit bug #3 5-col blank grid!) */}
          <section class="stat-strip-3" id="alerts-summary">
            <article class="kpi-card">
              <span class="kpi-label">진행 중 사건</span>
              <div class="kpi-value mono">{activeIncidents.length}</div>
            </article>
            <article class="kpi-card">
              <span class="kpi-label">최근 7일 원인 집계</span>
              <div class="kpi-value mono">{reasons7d.reduce((a, b) => a + causeCount(b), 0)}건</div>
            </article>
            <article class="kpi-card">
              <span class="kpi-label">주요 원인 (7일)</span>
              <div class="kpi-value small-val">{topCause ? `${topCause.label} (${causeCount(topCause)}회)` : '없음'}</div>
            </article>
          </section>

          {incStore?.stale && (
            <StatusNote tone="warn" text="사건 저장소 갱신이 지연되고 있습니다. Guard 서비스 상태를 확인하세요." />
          )}

          {reasons7d.length > 0 && (
            <section class="card">
              <div class="card-head">
                <h2>최근 7일 원인별 누적</h2>
              </div>
              <div class="rank-list">
                {reasons7d.map((r) => (
                  <div class="rank-item" key={r.label}>
                    <div class="rank-row">
                      <strong>{r.label}</strong>
                      <span class="mono small muted">
                        {causeCount(r)}회 · 총 {fmtDuration(r.total_seconds)}
                      </span>
                    </div>
                    <GaugeBar percent={(r.total_seconds / maxCauseSec) * 100} tone="warn" label={r.label} />
                  </div>
                ))}
              </div>
            </section>
          )}

          <section class="card">
            <div class="card-head">
              <h2>진행 중 사건 ({activeIncidents.length})</h2>
            </div>
            {activeIncidents.length === 0 ? (
              <EmptyState title="현재 진행 중인 경보 사건이 없습니다." />
            ) : (
              <div class="incident-list">
                {activeIncidents.map((inc) => (
                  <article class="incident-item" key={inc.id}>
                    <div class="incident-head">
                      <div class="cell-tags">
                        <Badge tone={inc.severity}>{severityLabel(inc.severity)}</Badge>
                        {inc.state === 'resolving' && <Badge tone="info">회복 확인 중</Badge>}
                        {inc.state === 'unknown' && <Badge tone="warn">관측 중단</Badge>}
                        <strong>{inc.reason}</strong>
                      </div>
                      <a
                        href={`#incident?id=${encodeURIComponent(inc.id)}`}
                        class="btn btn-secondary btn-sm"
                        onClick={(e) => {
                          e.preventDefault();
                          navigate('incident', { id: inc.id });
                        }}
                      >
                        상세 · 전달 기록
                      </a>
                    </div>
                    <div class="muted small mono">
                      발생 {fmtTime(inc.opened_at, true)} · 지속 {fmtDuration(Date.now() / 1000 - inc.opened_at)}
                      {inc.decision?.choice && ` · 대응: ${inc.decision.choice}`}
                    </div>
                    {/* Full 30m / 1h / 4h / 8h defer + ack + resume buttons (fixes audit bug #9!) */}
                    <div class="btn-group">
                      <button
                        type="button"
                        class="btn btn-ghost btn-sm"
                        disabled={busyInc === inc.id}
                        onClick={() => void decideIncident(inc.id, 'acknowledge')}
                      >
                        확인함
                      </button>
                      {[
                        [30, '30분 유예'],
                        [60, '1시간 유예'],
                        [240, '4시간 유예'],
                        [480, '8시간 유예'],
                      ].map(([m, label]) => (
                        <button
                          key={m}
                          type="button"
                          class="btn btn-ghost btn-sm"
                          disabled={busyInc === inc.id}
                          onClick={() => void decideIncident(inc.id, 'defer', m as number)}
                        >
                          {label}
                        </button>
                      ))}
                      {inc.decision?.choice && inc.decision.choice !== 'resume' && (
                        <button
                          type="button"
                          class="btn btn-ghost btn-sm"
                          disabled={busyInc === inc.id}
                          onClick={() => void decideIncident(inc.id, 'resume')}
                        >
                          알림 재개
                        </button>
                      )}
                    </div>
                  </article>
                ))}
              </div>
            )}
          </section>

          {resolvedIncidents.length > 0 && (
            <section class="card">
              <div class="card-head">
                <h2>해소된 사건 ({resolvedIncidents.length})</h2>
              </div>
              <ul class="compact-list">
                {resolvedIncidents.slice(0, 30).map((inc) => (
                  <li class="compact-row" key={inc.id}>
                    <div class="compact-main">
                      <div class="cell-tags">
                        <Badge tone="muted">{inc.recovery_unconfirmed ? '감시 종료' : '해소'}</Badge>
                        <Badge tone={inc.severity}>{severityLabel(inc.severity)}</Badge>
                        <strong>{inc.reason}</strong>
                      </div>
                      <span class="mono muted small">
                        {fmtTime(inc.opened_at, true)} → {fmtTime(inc.resolved_at || inc.observed_at || inc.updated_at, true)} (
                        {fmtDuration((inc.resolved_at || inc.observed_at || inc.updated_at || inc.opened_at) - inc.opened_at)})
                      </span>
                    </div>
                    <a
                      href={`#incident?id=${encodeURIComponent(inc.id)}`}
                      class="btn btn-ghost btn-sm"
                      onClick={(e) => {
                        e.preventDefault();
                        navigate('incident', { id: inc.id });
                      }}
                    >
                      보기
                    </a>
                  </li>
                ))}
              </ul>
            </section>
          )}
        </div>
      )}

      {tab === 'audit' && (
        <section class="card">
          <div class="card-head">
            <h2>컨트롤러 감사 기록</h2>
          </div>
          {audits.length === 0 ? (
            <EmptyState title="감사 기록이 없습니다." />
          ) : (
            <div class="table-wrap">
              <table class="data-table">
                <thead>
                  <tr>
                    <th>시각</th>
                    <th>요청자</th>
                    <th>작업</th>
                    <th>대상</th>
                    <th>결과</th>
                  </tr>
                </thead>
                <tbody>
                  {audits
                    .slice()
                    .reverse()
                    .map((a, idx) => (
                      <tr key={`${a.time}-${idx}`}>
                        <td class="mono small">{a.time.replace('T', ' ').slice(0, 19)}</td>
                        <td class="small">{a.actor || `uid:${a.uid ?? '?'}`}</td>
                        <td class="mono small">{a.action || a.op}</td>
                        <td class="mono small">{a.id || '—'}</td>
                        <td>
                          {a.ok ? (
                            <Badge tone="ok">성공</Badge>
                          ) : (
                            <span class="text-crit small">실패 · {a.error}</span>
                          )}
                        </td>
                      </tr>
                    ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      )}
    </div>
  );
}
