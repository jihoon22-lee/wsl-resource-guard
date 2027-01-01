import { useEffect, useRef, useState } from 'preact/hooks';
import { apiGet, apiPost } from '../api';
import { Sparkline, TimeSeriesChart, type SeriesDef } from '../components/Charts';
import { WatchButton, useRowOrder } from '../components/WatchList';
import { Badge, EmptyState, Modal, StatusNote } from '../components/Ui';
import { fmtGiBFromBytes, serviceStateInfo } from '../format';
import { loadServicesExtras, serviceMemoryData, servicesData, showNotice } from '../store';
import type { DiscoverCandidate, ServiceRow } from '../types';

const SERIES_COLORS = ['s-0', 's-1', 's-2', 's-3', 's-4', 's-5'];

function classifyLogLine(line: string): string {
  if (/\b(ERROR|FATAL|CRITICAL|Traceback|Exception|panic)\b/i.test(line)) return 'log-err';
  if (/\b(WARN|WARNING)\b/i.test(line)) return 'log-warn';
  return 'log-line';
}

export function ServicesView() {
  const svcs = servicesData.value?.services || [];
  const memPoints = serviceMemoryData.value;
  const [hoverTs, setHoverTs] = useState<number | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);

  // Confirm modal state
  const [confirmAct, setConfirmAct] = useState<{ service: ServiceRow; action: string; label: string } | null>(null);

  // Edit metadata modal state
  const [editSvc, setEditSvc] = useState<ServiceRow | null>(null);
  const [editName, setEditName] = useState('');
  const [editUrl, setEditUrl] = useState('');

  // Discover / register modal state
  const [discoverOpen, setDiscoverOpen] = useState(false);
  const [candidates, setCandidates] = useState<DiscoverCandidate[]>([]);
  const [discoverLoading, setDiscoverLoading] = useState(false);

  // Live Log viewer modal state
  const [logSvc, setLogSvc] = useState<ServiceRow | null>(null);
  const [logText, setLogText] = useState('');
  const [logContainers, setLogContainers] = useState<string[]>([]);
  const [selectedContainer, setSelectedContainer] = useState<string>('');
  const [logFollow, setLogFollow] = useState<boolean>(true);
  const [logFilter, setLogFilter] = useState<string>('');
  const [logLoading, setLogLoading] = useState<boolean>(false);
  const logPreRef = useRef<HTMLPreElement>(null);
  const logStreamRef = useRef<EventSource | null>(null);

  useEffect(() => {
    void loadServicesExtras();
  }, []);

  // Live log stream lifecycle
  useEffect(() => {
    if (logStreamRef.current) {
      logStreamRef.current.close();
      logStreamRef.current = null;
    }
    if (!logSvc) return;
    const sid = logSvc.id;
    const containerParam = selectedContainer ? `&container=${encodeURIComponent(selectedContainer)}` : '';

    if (logFollow && typeof EventSource !== 'undefined') {
      setLogLoading(true);
      const es = new EventSource(`/api/services/${encodeURIComponent(sid)}/logs/stream?lines=150${containerParam}`);
      logStreamRef.current = es;
      es.addEventListener('init', (ev: MessageEvent) => {
        try {
          const data = JSON.parse(ev.data);
          setLogText(data.text || '');
          if (Array.isArray(data.containers)) setLogContainers(data.containers);
        } catch {
          // Ignore.
        } finally {
          setLogLoading(false);
        }
      });
      es.addEventListener('chunk', (ev: MessageEvent) => {
        try {
          const data = JSON.parse(ev.data);
          if (data.text) {
            setLogText((prev) => (prev ? prev + '\n' + data.text : data.text).slice(-120000));
          }
        } catch {
          // Ignore.
        }
      });
      es.addEventListener('error', () => {
        setLogLoading(false);
      });
      return () => {
        es.close();
        logStreamRef.current = null;
      };
    } else {
      setLogLoading(true);
      void apiGet<{ text: string; containers?: string[] }>(
        `/api/services/${encodeURIComponent(sid)}/logs?lines=200${containerParam}`
      )
        .then((res) => {
          setLogText(res.text || '');
          if (Array.isArray(res.containers)) setLogContainers(res.containers);
        })
        .catch((err) => {
          setLogText(`로그를 불러오지 못했습니다: ${err instanceof Error ? err.message : ''}`);
        })
        .finally(() => setLogLoading(false));
    }
  }, [logSvc, selectedContainer, logFollow]);

  useEffect(() => {
    if (logFollow && logPreRef.current) {
      logPreRef.current.scrollTop = logPreRef.current.scrollHeight;
    }
  }, [logText, logFollow]);

  const runAction = async (svc: ServiceRow, action: string, confirmed = false) => {
    setBusyId(svc.id);
    try {
      const res = await apiPost<{ message: string }>(`/api/services/${encodeURIComponent(svc.id)}/action`, {
        action,
        confirmed,
      });
      showNotice(`${svc.name}: ${res.message}`, 'ok');
      setConfirmAct(null);
      await loadServicesExtras();
    } catch (err) {
      showNotice(err instanceof Error ? err.message : '서비스 제어 실패', 'crit');
    } finally {
      setBusyId(null);
    }
  };

  const requestAction = (svc: ServiceRow, action: string, label: string) => {
    if (svc.category === 'foundation' || action === 'remove') {
      setConfirmAct({ service: svc, action, label });
    } else {
      void runAction(svc, action, false);
    }
  };

  const openEdit = (svc: ServiceRow) => {
    setEditSvc(svc);
    setEditName(svc.name);
    setEditUrl(svc.url || '');
  };

  const saveEdit = async (e: Event) => {
    e.preventDefault();
    if (!editSvc) return;
    try {
      const res = await apiPost<{ message: string }>(`/api/services/${encodeURIComponent(editSvc.id)}/update`, {
        name: editName,
        url: editUrl,
      });
      showNotice(res.message, 'ok');
      setEditSvc(null);
      await loadServicesExtras();
    } catch (err) {
      showNotice(err instanceof Error ? err.message : '서비스 정보 수정 실패', 'crit');
    }
  };

  const openDiscover = async () => {
    setDiscoverOpen(true);
    setDiscoverLoading(true);
    try {
      setCandidates(await apiGet<DiscoverCandidate[]>('/api/discover'));
    } catch (err) {
      showNotice(err instanceof Error ? err.message : '서비스 검색 실패', 'crit');
    } finally {
      setDiscoverLoading(false);
    }
  };

  const registerCandidate = async (c: DiscoverCandidate) => {
    try {
      const res = await apiPost<{ message: string }>('/api/services/register', { key: c.key });
      showNotice(`${c.name}: ${res.message}`, 'ok');
      setCandidates((prev) => prev.filter((item) => item.key !== c.key));
      await loadServicesExtras();
    } catch (err) {
      showNotice(err instanceof Error ? err.message : '서비스 등록 실패', 'crit');
    }
  };

  const openLogs = (svc: ServiceRow) => {
    setSelectedContainer('');
    setLogContainers(svc.containers?.map((c) => c.name) || []);
    setLogFilter('');
    setLogFollow(true);
    setLogText('');
    setLogSvc(svc);
  };

  const appOrder = useRowOrder(!!confirmAct);
  const foundationOrder = useRowOrder(!!confirmAct);
  if (!servicesData.value) {
    return <StatusNote text="서비스 목록을 불러오는 중입니다…" />;
  }

  const apps = svcs.filter((s) => s.category !== 'foundation');
  const foundations = svcs.filter((s) => s.category === 'foundation');

  // Build service memory chart series (with null breaks on missing samples -> splits SVG path M!)
  const memDomain: [number, number] =
    memPoints.length >= 2
      ? [memPoints[0].timestamp, memPoints[memPoints.length - 1].timestamp]
      : [Date.now() / 1000 - 3600, Date.now() / 1000];

  const peakById = new Map<string, number>();
  for (const pt of memPoints) {
    for (const [sid, bytes] of Object.entries(pt.services || {})) {
      if (typeof bytes === 'number' && bytes > (peakById.get(sid) ?? -1)) {
        peakById.set(sid, bytes);
      }
    }
  }
  const trackedIds = Array.from(peakById.entries())
    .sort((a, b) => b[1] - a[1])
    .slice(0, 6)
    .map(([sid]) => sid);
  const nameById = new Map(svcs.map((s) => [s.id, s.name]));
  const memSeries: SeriesDef[] = trackedIds.map((sid, idx) => ({
    id: sid,
    label: nameById.get(sid) || sid,
    colorClass: SERIES_COLORS[idx % SERIES_COLORS.length],
    points: memPoints.map((pt) => ({
      ts: pt.timestamp,
      value: pt.services && typeof pt.services[sid] === 'number' ? pt.services[sid] / 1024 ** 3 : null,
    })),
  }));

  const sparkFor = (sid: string) =>
    memPoints.slice(-36).map((pt) => (pt.services && typeof pt.services[sid] === 'number' ? pt.services[sid] : null));

  const renderTable = (rows: ServiceRow[], isFoundation: boolean) => {
    const { sorted, events } = (isFoundation ? foundationOrder : appOrder).arrange(rows, (s) => s.id);
    return (
    <div class="table-wrap">
      <table class="data-table">
        <thead>
          <tr>
            <th>서비스</th>
            <th>상태 · 응답</th>
            <th>자동 실행</th>
            <th class="num">메모리 · 추이</th>
            <th>제어</th>
          </tr>
        </thead>
        <tbody {...events}>
          {sorted.map((svc) => {
            const st = serviceStateInfo(svc.state);
            const isTailscale = svc.target === 'tailscaled.service';
            const busy = busyId === svc.id;
            return (
              <tr key={svc.id}>
                <td>
                  <div class="cell-primary">
                    {svc.url ? (
                      <a href={svc.url} target="_blank" rel="noopener noreferrer" class="svc-link">
                        <strong>{svc.name}</strong> ↗
                      </a>
                    ) : (
                      <strong>{svc.name}</strong>
                    )}
                    <WatchButton kind="service" id={svc.id} label={svc.name} />
                    <span class="mono muted small">{svc.target}</span>
                  </div>
                  {svc.error && <div class="text-crit small">{svc.error}</div>}
                  {svc.containers && svc.containers.length > 0 && (
                    <div class="container-meta-list">
                      <div class="cell-tags">
                        {svc.containers.map((c) => {
                          const unhealthy = c.health === 'unhealthy';
                          const tone = unhealthy ? 'crit' : c.state === 'running' ? 'ok' : 'muted';
                          return (
                            <Badge key={c.name} tone={tone}>
                              {c.name}
                              {c.memory_bytes != null ? ` · ${fmtGiBFromBytes(c.memory_bytes, 2)}` : ''}
                              {c.restart_count && c.restart_count > 0 ? ` · 재시작 ${c.restart_count}회` : ''}
                              {unhealthy ? ' · unhealthy' : ''}
                            </Badge>
                          );
                        })}
                      </div>
                      {svc.containers.map((c) =>
                        c.health_log && c.health_log.length > 0 ? (
                          <div key={`hlog-${c.name}`} class="health-log-box mono small">
                            <strong>{c.name} healthcheck:</strong>{' '}
                            {c.health_log[c.health_log.length - 1]}
                          </div>
                        ) : null
                      )}
                    </div>
                  )}
                </td>
                <td>
                  <div class="cell-tags">
                    <Badge tone={st.tone}>{st.label}</Badge>
                    {svc.health && svc.health.ok === true && (
                      <Badge tone="ok">
                        HTTP {svc.health.status}
                        {svc.health.latency_ms != null ? ` · ${svc.health.latency_ms}ms` : ''}
                      </Badge>
                    )}
                    {svc.health && svc.health.ok === false && (
                      <Badge tone="warn">{svc.health.error || `HTTP ${svc.health.status}`}</Badge>
                    )}
                  </div>
                  <div class="muted small">{svc.detail}</div>
                </td>
                <td>
                  <button
                    type="button"
                    class={`btn btn-sm ${svc.autostart ? 'btn-secondary' : 'btn-ghost'}`}
                    disabled={busy || (isTailscale && svc.autostart)}
                    title={isTailscale ? 'Tailscale 자동 실행 해제는 PC 터미널 전용입니다.' : '부팅 시 자동 실행 전환'}
                    onClick={() =>
                      requestAction(
                        svc,
                        svc.autostart ? 'autostart-off' : 'autostart-on',
                        svc.autostart ? '자동 실행 끄기' : '자동 실행 켜기'
                      )
                    }
                  >
                    {svc.autostart ? '자동 실행 켜짐' : '자동 실행 꺼짐'}
                  </button>
                </td>
                {/* Clean inline-aligned memory + sparkline (fixes audit bug #5) */}
                <td class="num">
                  <div class="mem-spark-cell">
                    <span class="mono">{fmtGiBFromBytes(svc.memory_bytes, 2)}</span>
                    <Sparkline values={sparkFor(svc.id)} label={`${svc.name} 메모리 추이`} />
                  </div>
                </td>
                <td>
                  <div class="btn-group">
                    {svc.state !== 'active' ? (
                      <button
                        type="button"
                        class="btn btn-primary btn-sm"
                        disabled={busy}
                        onClick={() => requestAction(svc, 'start', '시작')}
                      >
                        시작
                      </button>
                    ) : (
                      <>
                        <button
                          type="button"
                          class="btn btn-secondary btn-sm"
                          disabled={busy || isTailscale}
                          onClick={() => requestAction(svc, 'restart', '재시작')}
                        >
                          재시작
                        </button>
                        <button
                          type="button"
                          class="btn btn-ghost btn-sm"
                          disabled={busy || isTailscale}
                          onClick={() => requestAction(svc, 'stop', '중지')}
                        >
                          중지
                        </button>
                      </>
                    )}
                    <button type="button" class="btn btn-ghost btn-sm" onClick={() => openLogs(svc)}>
                      로그
                    </button>
                    <button type="button" class="btn btn-ghost btn-sm" onClick={() => openEdit(svc)}>
                      편집
                    </button>
                    {!isFoundation && (
                      <button
                        type="button"
                        class="btn btn-ghost btn-sm text-crit"
                        disabled={busy}
                        onClick={() => requestAction(svc, 'remove', '등록 삭제')}
                      >
                        삭제
                      </button>
                    )}
                  </div>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
    );
  };

  const filteredLogLines = logText
    .split('\n')
    .filter((line) => !logFilter.trim() || line.toLowerCase().includes(logFilter.trim().toLowerCase()));

  return (
    <div id="view-services" class="view-stack">
      <div class="view-header">
        <div>
          <h1>서비스 관리</h1>
          <p class="muted">자동 실행 설정과 현재 실행 상태를 독립적으로 제어하고, 컨테이너별 실시간 로그를 확인합니다.</p>
        </div>
        <button type="button" class="btn btn-primary btn-sm" onClick={() => void openDiscover()}>
          + 서비스 등록
        </button>
      </div>

      <section class="card">
        <div class="card-head">
          <h2>앱 서비스 ({apps.length})</h2>
        </div>
        {apps.length === 0 ? <EmptyState title="등록된 앱 서비스가 없습니다." /> : renderTable(apps, false)}
      </section>

      {foundations.length > 0 && (
        <section class="card">
          <div class="card-head">
            <h2>기반 서비스 ({foundations.length})</h2>
            <span class="muted small">Tailscale 중지·자동 실행 해제는 보안을 위해 PC 터미널에서만 가능합니다.</span>
          </div>
          {renderTable(foundations, true)}
        </section>
      )}

      {memSeries.length > 0 && (
        <TimeSeriesChart
          id="service-memory-chart"
          title="서비스별 메모리 추이 (24시간)"
          unit="GiB"
          series={memSeries}
          domain={memDomain}
          hoverTs={hoverTs}
          onHoverTs={setHoverTs}
          formatVal={(v) => `${v.toFixed(2)} GiB`}
        />
      )}

      {/* Confirmation modal */}
      <Modal
        open={Boolean(confirmAct)}
        title={confirmAct ? `${confirmAct.service.name} · ${confirmAct.label}` : ''}
        onClose={() => setConfirmAct(null)}
      >
        {confirmAct && (
          <div class="modal-stack">
            <p>{confirmAct.service.notice || '이 작업을 진행하면 실행 중인 서비스가 영향을 받을 수 있습니다.'}</p>
            {confirmAct.action === 'remove' && (
              <p class="muted">자동 실행을 해제하고 중지한 뒤 대시보드 등록만 삭제합니다. 앱 데이터와 볼륨은 보존됩니다.</p>
            )}
            <div class="modal-actions">
              <button type="button" class="btn btn-ghost" onClick={() => setConfirmAct(null)}>
                취소
              </button>
              <button
                type="button"
                class="btn btn-danger"
                onClick={() => void runAction(confirmAct.service, confirmAct.action, true)}
              >
                확인 후 실행
              </button>
            </div>
          </div>
        )}
      </Modal>

      {/* Edit metadata modal */}
      <Modal open={Boolean(editSvc)} title={`서비스 정보 편집 · ${editSvc?.name || ''}`} onClose={() => setEditSvc(null)}>
        {editSvc && (
          <form class="modal-stack" onSubmit={saveEdit}>
            <label class="field">
              <span class="field-label">표시 이름</span>
              <input
                type="text"
                class="input"
                required
                maxLength={80}
                value={editName}
                onInput={(e) => setEditName((e.target as HTMLInputElement).value)}
              />
            </label>
            <label class="field">
              <span class="field-label">접속 URL (비우면 링크·HTTP 헬스 체크 해제)</span>
              <input
                type="url"
                class="input mono"
                placeholder="https://host.ts.net:8080"
                value={editUrl}
                onInput={(e) => setEditUrl((e.target as HTMLInputElement).value)}
              />
            </label>
            <div class="modal-actions">
              <button type="button" class="btn btn-ghost" onClick={() => setEditSvc(null)}>
                취소
              </button>
              <button type="submit" class="btn btn-primary">
                저장
              </button>
            </div>
          </form>
        )}
      </Modal>

      {/* Discover modal */}
      <Modal open={discoverOpen} title="새 서비스 등록" onClose={() => setDiscoverOpen(false)} wide>
        {discoverLoading ? (
          <StatusNote text="등록 가능한 systemd / Compose 서비스를 검색하는 중입니다…" />
        ) : candidates.length === 0 ? (
          <EmptyState title="새로 등록할 수 있는 서비스가 없습니다." />
        ) : (
          <ul class="compact-list">
            {candidates.map((c) => (
              <li class="compact-row" key={c.key}>
                <div class="compact-main">
                  <strong>{c.name}</strong>
                  <span class="mono muted small">
                    [{c.kind}] {c.target}
                  </span>
                  {c.launcher_error && <span class="text-warn small">{c.launcher_error}</span>}
                </div>
                <button
                  type="button"
                  class="btn btn-primary btn-sm"
                  disabled={Boolean(c.launcher_error)}
                  onClick={() => void registerCandidate(c)}
                >
                  등록
                </button>
              </li>
            ))}
          </ul>
        )}
      </Modal>

      {/* Live Log Viewer modal */}
      <Modal
        open={Boolean(logSvc)}
        title={`로그 · ${logSvc?.name || ''}`}
        onClose={() => setLogSvc(null)}
        wide
      >
        {logSvc && (
          <div class="modal-stack">
            <div class="log-toolbar">
              {logContainers.length > 0 && (
                <select
                  class="input input-sm"
                  value={selectedContainer}
                  onChange={(e) => setSelectedContainer((e.target as HTMLSelectElement).value)}
                  aria-label="컨테이너 선택"
                >
                  <option value="">전체 컨테이너 ({logContainers.length})</option>
                  {logContainers.map((cname) => (
                    <option key={cname} value={cname}>
                      {cname}
                    </option>
                  ))}
                </select>
              )}
              <input
                type="search"
                class="input input-sm"
                placeholder="로그 필터…"
                value={logFilter}
                onInput={(e) => setLogFilter((e.target as HTMLInputElement).value)}
              />
              <button
                type="button"
                class={`btn btn-sm ${logFollow ? 'btn-primary' : 'btn-secondary'}`}
                onClick={() => setLogFollow(!logFollow)}
              >
                {logFollow ? '● 실시간 Follow 중' : 'Follow 켜기'}
              </button>
            </div>
            {logLoading && !logText ? (
              <StatusNote text="로그를 불러오는 중입니다…" />
            ) : (
              <pre ref={logPreRef} class="log-viewer">
                {filteredLogLines.length === 0 ? (
                  <span class="muted">표시할 로그가 없습니다.</span>
                ) : (
                  filteredLogLines.map((line, i) => (
                    <div key={i} class={classifyLogLine(line)}>
                      {line}
                    </div>
                  ))
                )}
              </pre>
            )}
          </div>
        )}
      </Modal>
    </div>
  );
}
