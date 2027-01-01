import { useEffect, useState } from 'preact/hooks';
import { apiPost } from '../api';
import { GaugeBar } from '../components/Charts';
import { HistoryExplorer } from './HistoryExplorer';
import { Badge, EmptyState, StatusNote } from '../components/Ui';
import { fmtDuration, fmtTime, severityLabel } from '../format';
import { currentRoute, navigate } from '../router';
import {
  auditData,
  historyRange,
  incidentsData,
  loadTimelineData,
  showNotice,
} from '../store';

type TimelineTab = 'charts' | 'incidents' | 'audit';
export function TimelineView() {
  const paramTab = currentRoute.value.params.tab as TimelineTab | undefined;
  const [tab, setTab] = useState<TimelineTab>(
    paramTab && ['charts', 'incidents', 'audit'].includes(paramTab) ? paramTab : 'charts'
  );
  const [busyInc, setBusyInc] = useState<string | null>(null);

  useEffect(() => {
    if (paramTab && ['charts', 'incidents', 'audit'].includes(paramTab)) {
      setTab(paramTab);
    }
  }, [paramTab]);

  useEffect(() => {
    if (!currentRoute.value.params.at) void loadTimelineData(historyRange.value);
  }, []);

  const switchTab = (next: TimelineTab) => {
    setTab(next);
    navigate('timeline', { tab: next });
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

  const incStore = incidentsData.value;
  const audits = auditData.value;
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
          <p class="muted">자원 추이 그래프에서 표본과 구간을 선택해 당시 자원 점유와 사건을 조사합니다.</p>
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

      {tab === 'charts' && <HistoryExplorer />}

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
                      <a class="btn btn-ghost btn-sm" href={`#timeline?tab=charts&at=${inc.opened_at}`}>당시 자원</a>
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
                    <a class="btn btn-ghost btn-sm" href={`#timeline?tab=charts&at=${inc.opened_at}`}>당시 자원</a>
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
