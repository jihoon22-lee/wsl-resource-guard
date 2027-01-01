import { memo } from 'preact/compat';
import type { SessionRow } from '../types';
import { useEffect, useState } from 'preact/hooks';
import { Badge, EmptyState, StatusNote } from '../components/Ui';
import { fmtDuration, fmtGiBFromKiB, fmtPid, fmtTime } from '../format';
import { useRowOrder, WatchButton } from '../components/WatchList';
import { Distribution, ProcessDiagnostics } from '../components/WorkloadInsights';
import { currentRoute, navigate } from '../router';
import { loadSessionHistory, monitorData, sessionHistoryData } from '../store';

type WorkloadTab = 'projects' | 'sessions' | 'mcp' | 'other' | 'history';

// Search toggles row visibility without unmounting every process and action.
const SessionCells = memo(function SessionCells({ row: s }: { row: SessionRow }) {
  const tid = s.identity?.id;
  return (
    <>
      <td>
        <div class="cell-primary">
          <strong>{s.root_name}</strong>
          {tid && <WatchButton kind="session" id={tid} label={s.provider + ' · ' + s.root_pid} />}
          <span class="mono muted small">PID {fmtPid(s.root_pid)}</span>
        </div>
        <div class="cell-tags">
          <Badge tone="muted">{s.provider}</Badge>
          {s.persistent && <Badge tone="info">공유 서버</Badge>}
          {s.stale && <Badge tone="warn">오래됨</Badge>}
          {s.mcp_count > 0 && <Badge tone="muted">MCP {s.mcp_count}</Badge>}
        </div>
      </td>
      <td>{s.project || '—'}</td>
      <td class="num mono">{fmtGiBFromKiB(s.rss_kib, 2)}</td>
      <td class="num mono">{fmtGiBFromKiB(s.swap_kib, 2)}</td>
      <td class="num mono">{s.cpu_percent != null ? `${s.cpu_percent.toFixed(1)}%` : '—'}</td>
      <td class="num mono">{fmtDuration(s.age_seconds)}</td>
      <td>
        {tid ? (
          <a
            href={`#target?id=${encodeURIComponent(tid)}`}
            class="btn btn-secondary btn-sm"
            onClick={(e) => {
              e.preventDefault();
              navigate('target', { id: tid });
            }}
          >
            {s.killable ? '조사 · 종료' : '상세 보기'}
          </a>
        ) : (
          <span class="muted small">식별자 없음</span>
        )}
      </td>
    </>
  );
});

export function WorkloadsView() {
  const paramTab = currentRoute.value.params.tab as WorkloadTab | undefined;
  const [tab, setTab] = useState<WorkloadTab>(
    paramTab && ['projects', 'sessions', 'mcp', 'other', 'history'].includes(paramTab) ? paramTab : 'sessions'
  );
  const [query, setQuery] = useState('');
  const { arrange, resetOrder } = useRowOrder();

  useEffect(() => {
    if (paramTab && ['projects', 'sessions', 'mcp', 'other', 'history'].includes(paramTab)) {
      setTab(paramTab);
    }
  }, [paramTab]);

  useEffect(() => {
    if (tab === 'history' && sessionHistoryData.value.length === 0) {
      void loadSessionHistory();
    }
  }, [tab]);

  const mon = monitorData.value;
  if (!mon) {
    return <StatusNote text="워크로드 정보를 불러오는 중입니다…" />;
  }

  const q = query.trim().toLowerCase();
  const match = (...fields: Array<string | number | undefined>) =>
    !q || fields.some((f) => String(f ?? '').toLowerCase().includes(q));

  const { sorted: projects, events: projectEvents } = arrange(
    mon.top.filter((r) => match(r.project, r.provider, r.root_pid)), (r) => r.project + ':' + r.root_pid);
  const { sorted: allSessions, events: sessionEvents } = arrange(mon.sessions,
    (r) => r.identity?.id || String(r.root_pid));
  const sessions = allSessions.filter((r) => match(r.project, r.provider, r.root_name, r.root_pid));
  const visible = new Set(sessions);
  const { sorted: mcpGroups, events: mcpEvents } = arrange(
    mon.mcp.filter((r) => match(r.project, r.provider, r.root_name, r.root_pid)),
    (r) => r.identity?.id || String(r.root_pid));
  const { sorted: others, events: otherEvents } = arrange(
    mon.top_other.filter((r) => match(r.name, r.pid)), (r) => String(r.pid));
  const history = sessionHistoryData.value.filter((r) => match(r.project, r.provider, r.root_name, r.root_pid));

  const projectTotals = new Map<string, number>();
  for (const p of projects) projectTotals.set(p.project, (projectTotals.get(p.project) ?? 0) + p.rss_kib);
  const distribution = tab === 'projects'
    ? Array.from(projectTotals, ([name, rss]) => ({ id: name, label: name, rss, filter: name }))
    : (tab === 'sessions' ? sessions : tab === 'mcp' ? mcpGroups : []).map((r) => ({
      id: String(r.root_pid), label: (tab === 'mcp' ? r.root_name : r.project) + ' · ' + r.root_pid,
      rss: r.rss_kib, filter: String(r.root_pid),
    }));
  const switchTab = (next: WorkloadTab) => {
    resetOrder();
    setTab(next);
    navigate('workloads', { tab: next });
  };

  return (
    <div id="view-workloads" class="view-stack">
      <div class="view-header">
        <div>
          <h1>워크로드</h1>
          <p class="muted">프로젝트별 메모리, LLM 세션, MCP 도구, 기타 프로세스 및 7일 세션 이력을 한곳에서 조사합니다.</p>
        </div>
        <div class="search-wrap">
          <input
            type="search"
            class="input"
            placeholder="프로젝트, 도구, PID 검색…"
            value={query}
            onInput={(e) => setQuery((e.target as HTMLInputElement).value)}
            aria-label="워크로드 검색"
          />
        </div>
      </div>

      <div class="subtabs" role="tablist">
        {(
          [
            ['sessions', `LLM 세션 (${mon.sessions.length})`],
            ['projects', `프로젝트별 (${mon.top.length})`],
            ['mcp', `MCP 도구 (${mon.mcp.length})`],
            ['other', `기타 상위 (${mon.top_other.length})`],
            ['history', '7일 세션 이력'],
          ] as Array<[WorkloadTab, string]>
        ).map(([id, label]) => (
          <button
            key={id}
            type="button"
            role="tab"
            aria-selected={tab === id}
            class={`subtab${tab === id ? ' is-active' : ''}`}
            onClick={() => switchTab(id)}
          >
            {label}
          </button>
        ))}
      </div>

      {tab === 'sessions' && <ProcessDiagnostics monitor={mon} />}
      {!!distribution.length && <Distribution entries={distribution} filter={setQuery} />}
      {tab === 'sessions' && (
        <section class="card" id="sessions-table">
          {!sessions.length && <EmptyState title={q ? "일치하는 세션이 없습니다." : "감지된 LLM 세션이 없습니다."} />}
          <div class="table-wrap" hidden={!sessions.length}>
              <table class={allSessions.length > 100 ? 'data-table large-session-table' : 'data-table'}>
                <thead>
                  <tr>
                    <th>대상</th>
                    <th>프로젝트</th>
                    <th class="num">RSS</th>
                    <th class="num">Swap</th>
                    <th class="num">CPU</th>
                    <th class="num">경과</th>
                    <th>상태 · 조사</th>
                  </tr>
                </thead>
                <tbody {...sessionEvents}>
                  {allSessions.map((s) => (
                    <tr key={s.identity?.id || s.root_pid} hidden={!visible.has(s)}>
                      <SessionCells row={s} />
                    </tr>
                  ))}
                </tbody>
              </table>
          </div>
        </section>
      )}

      {tab === 'projects' && (
        <section class="card">
          {projects.length === 0 ? (
            <EmptyState title="감지된 프로젝트 워크로드가 없습니다." />
          ) : (
            <div class="table-wrap">
              <table class="data-table">
                <thead>
                  <tr>
                    <th>프로젝트</th>
                    <th>에이전트</th>
                    <th class="num">RSS</th>
                    <th class="num">Swap</th>
                    <th class="num">프로세스</th>
                    <th class="num">MCP</th>
                    <th class="num">루트 PID</th>
                  </tr>
                </thead>
                <tbody {...projectEvents}>
                  {projects.map((p) => (
                    <tr key={`${p.project}-${p.root_pid}`}>
                      <td><strong>{p.project}</strong> <WatchButton kind="project" id={p.project} label={p.project} /></td>
                      <td><Badge tone="muted">{p.provider}</Badge></td>
                      <td class="num mono">{fmtGiBFromKiB(p.rss_kib, 2)}</td>
                      <td class="num mono">{fmtGiBFromKiB(p.swap_kib, 2)}</td>
                      <td class="num mono">{p.process_count}</td>
                      <td class="num mono">{p.mcp_count}</td>
                      <td class="num mono">{fmtPid(p.root_pid)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      )}

      {tab === 'mcp' && (
        <section class="card">
          {mcpGroups.length === 0 ? (
            <EmptyState title="실행 중인 MCP 도구 트리가 없습니다." />
          ) : (
            <div class="table-wrap">
              <table class="data-table">
                <thead>
                  <tr>
                    <th>도구</th>
                    <th>프로젝트</th>
                    <th class="num">RSS</th>
                    <th class="num">프로세스</th>
                    <th class="num">경과</th>
                    <th>조사</th>
                  </tr>
                </thead>
                <tbody {...mcpEvents}>
                  {mcpGroups.map((g) => {
                    const tid = g.identity?.id;
                    return (
                      <tr key={tid || g.root_pid}>
                        <td>
                          <div class="cell-primary">
                            <strong>{g.identity?.name || g.root_name}</strong>
                            <span class="mono muted small">PID {fmtPid(g.root_pid)}</span>
                          </div>
                        </td>
                        <td>{g.project || '—'}</td>
                        <td class="num mono">{fmtGiBFromKiB(g.rss_kib, 2)}</td>
                        <td class="num mono">{g.process_count}</td>
                        <td class="num mono">{fmtDuration(g.age_seconds)}</td>
                        <td>
                          {tid ? (
                            <a
                              href={`#target?id=${encodeURIComponent(tid)}`}
                              class="btn btn-secondary btn-sm"
                              onClick={(e) => {
                                e.preventDefault();
                                navigate('target', { id: tid });
                              }}
                            >
                              {g.killable ? '조사 · 종료' : '상세 보기'}
                            </a>
                          ) : (
                            <span class="muted small">—</span>
                          )}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </section>
      )}

      {tab === 'other' && (
        <section class="card">
          {others.length === 0 ? (
            <EmptyState title="기타 상위 메모리 프로세스가 없습니다." />
          ) : (
            <div class="table-wrap">
              <table class="data-table">
                <thead>
                  <tr>
                    <th>프로세스</th>
                    <th class="num">PID</th>
                    <th class="num">RSS</th>
                    <th class="num">Swap</th>
                    <th class="num">경과</th>
                  </tr>
                </thead>
                <tbody {...otherEvents}>
                  {others.map((o) => (
                    <tr key={o.pid}>
                      <td><strong>{o.name}</strong></td>
                      <td class="num mono">{fmtPid(o.pid)}</td>
                      <td class="num mono">{fmtGiBFromKiB(o.rss_kib, 2)}</td>
                      <td class="num mono">{fmtGiBFromKiB(o.swap_kib, 2)}</td>
                      <td class="num mono">{fmtDuration(o.age_seconds)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      )}

      {tab === 'history' && (
        <section class="card">
          {history.length === 0 ? (
            <EmptyState title="최근 7일 세션 이력이 없습니다." />
          ) : (
            <div class="table-wrap">
              <table class="data-table">
                <thead>
                  <tr>
                    <th>프로젝트 · 에이전트</th>
                    <th class="num">PID</th>
                    <th class="num">최고 RSS</th>
                    <th class="num">최대 MCP</th>
                    <th class="num">지속 시간</th>
                    <th>마지막 관측</th>
                    <th>상태</th>
                  </tr>
                </thead>
                <tbody>
                  {history.map((h) => (
                    <tr key={`${h.root_pid}-${h.started_at}`}>
                      <td>
                        <strong>{h.project || h.root_name}</strong>{' '}
                        <Badge tone="muted">{h.provider}</Badge>
                      </td>
                      <td class="num mono">{fmtPid(h.root_pid)}</td>
                      <td class="num mono">{fmtGiBFromKiB(h.peak_rss_kib, 2)}</td>
                      <td class="num mono">{h.peak_mcp_count}</td>
                      <td class="num mono">{fmtDuration(h.duration_seconds)}</td>
                      <td class="mono small">{fmtTime(h.last_seen, true)}</td>
                      <td>
                        <Badge tone={h.ended ? 'muted' : 'ok'}>{h.ended ? '종료됨' : '실행 중'}</Badge>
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
