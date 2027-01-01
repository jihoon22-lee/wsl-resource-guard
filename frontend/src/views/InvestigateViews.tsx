import { useEffect, useState } from 'preact/hooks';
import { apiGet, apiPost } from '../api';
import { Badge, EmptyState, StatusNote } from '../components/Ui';
import { fmtDuration, fmtGiBFromKiB, fmtPid, fmtTime, severityLabel } from '../format';
import { currentRoute, navigate } from '../router';
import { showNotice } from '../store';
import type { ActionRecord, IncidentDelivery, IncidentDeliveryEnvelope, IncidentRow, TargetDetail } from '../types';

export function extractIncidentDeliveries(
  delivery: IncidentRow['delivery']
): Array<[string, IncidentDelivery]> {
  if (!delivery || typeof delivery !== 'object') return [];
  const env = delivery as IncidentDeliveryEnvelope;
  if (env.destinations && typeof env.destinations === 'object' && !Array.isArray(env.destinations)) {
    return Object.entries(env.destinations).filter(
      (entry): entry is [string, IncidentDelivery] =>
        Boolean(entry[1] && typeof entry[1] === 'object' && 'status' in entry[1])
    );
  }
  return Object.entries(delivery as Record<string, unknown>).filter(
    (entry): entry is [string, IncidentDelivery] =>
      Boolean(entry[1] && typeof entry[1] === 'object' && 'channel' in (entry[1] as object) && 'status' in (entry[1] as object))
  );
}

type BadgeTone = 'ok' | 'warn' | 'crit' | 'muted' | 'info' | 'normal' | 'warning' | 'critical' | 'unknown';

export function incidentStateBadge(inc: IncidentRow): { tone: BadgeTone; label: string } {
  if (inc.state === 'resolved') {
    if (inc.recovery_unconfirmed) return { tone: 'muted', label: '감시 종료 · 회복 미확인' };
    if (inc.recovery_pending) return { tone: 'info', label: '회복 확인 대기' };
    return { tone: 'muted', label: '해소됨' };
  }
  if (inc.state === 'resolving') return { tone: 'info', label: '회복 확인 중' };
  if (inc.state === 'unknown') return { tone: 'warn', label: '관측 중단' };
  return { tone: inc.severity, label: severityLabel(inc.severity) };
}

export function IncidentDetailView() {
  const id = currentRoute.value.params.id || '';
  const [incident, setIncident] = useState<IncidentRow | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  const load = async () => {
    if (!id) return;
    try {
      const res = await apiGet<{ incident: IncidentRow }>(`/api/incidents?id=${encodeURIComponent(id)}`);
      setIncident(res.incident);
      setError('');
    } catch (err) {
      setError(err instanceof Error ? err.message : '사건을 불러오지 못했습니다.');
    }
  };

  useEffect(() => {
    void load();
  }, [id]);

  const decide = async (choice: 'acknowledge' | 'defer' | 'resume', minutes?: number) => {
    setBusy(true);
    try {
      const res = await apiPost<{ message: string }>(`/api/incidents/${encodeURIComponent(id)}/decision`, {
        choice,
        minutes,
      });
      showNotice(res.message, 'ok');
      await load();
    } catch (err) {
      showNotice(err instanceof Error ? err.message : '사건 대응 실패', 'crit');
    } finally {
      setBusy(false);
    }
  };

  if (error) return <StatusNote tone="crit" text={error} />;
  if (!incident) return <StatusNote text="사건 상세 정보를 불러오는 중입니다…" />;

  const deliveries = extractIncidentDeliveries(incident.delivery);
  const badge = incidentStateBadge(incident);
  const isOpen = incident.state !== 'resolved';
  const quickAction = currentRoute.value.params.quick || '';

  return (
    <div id="incident-detail" class="view-stack">
      <div class="view-header">
        <div>
          <a
            href="#timeline?tab=incidents"
            class="back-link"
            onClick={(e) => {
              e.preventDefault();
              navigate('timeline', { tab: 'incidents' });
            }}
          >
            ← 타임라인 사건 목록
          </a>
          <h1>{incident.reason}</h1>
        </div>
        <div class="cell-tags">
          <Badge tone={badge.tone}>{badge.label}</Badge>
          {incident.stale && <Badge tone="warn">마지막 확인값</Badge>}
        </div>
      </div>

      {isOpen && quickAction === 'defer60' && (
        <div class="alert-banner tone-warn">
          <div class="alert-banner-head">
            <strong>푸시 알림 빠른 대응 · 1시간 유예 요청</strong>
            <button type="button" class="btn btn-primary btn-sm" disabled={busy} onClick={() => void decide('defer', 60)}>
              1시간 유예 확인
            </button>
          </div>
          <p class="muted small">보안을 위해 알림 클릭 시 자동 변경하지 않고 확인 후 1시간 재알림을 유예합니다.</p>
        </div>
      )}

      <section class="card">
        {incident.guidance && <p class="small">{incident.guidance}</p>}
        <dl class="kv-list">
          <div class="kv-item">
            <dt>사건 ID</dt>
            <dd class="mono small">{incident.id}</dd>
          </div>
          <div class="kv-item">
            <dt>발생 시각</dt>
            <dd class="mono small">{fmtTime(incident.opened_at, true)}{' '}
              <a href={`#timeline?tab=charts&at=${incident.opened_at}`}>당시 자원 보기 →</a>
            </dd>
          </div>
          {incident.observed_at && (
            <div class="kv-item">
              <dt>최근 관측</dt>
              <dd class="mono small">{fmtTime(incident.observed_at, true)}</dd>
            </div>
          )}
          {incident.resolved_at && (
            <div class="kv-item">
              <dt>해소 시각</dt>
              <dd class="mono small">{fmtTime(incident.resolved_at, true)}</dd>
            </div>
          )}
          <div class="kv-item">
            <dt>현재 대응</dt>
            <dd>{incident.decision?.choice || '미지정'}</dd>
          </div>
        </dl>

        {isOpen && (
          <div class="btn-group">
            <button type="button" class="btn btn-secondary btn-sm" disabled={busy} onClick={() => void decide('acknowledge')}>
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
                class="btn btn-secondary btn-sm"
                disabled={busy}
                onClick={() => void decide('defer', m as number)}
              >
                {label}
              </button>
            ))}
            <button type="button" class="btn btn-ghost btn-sm" disabled={busy} onClick={() => void decide('resume')}>
              알림 재개
            </button>
          </div>
        )}
      </section>

      {incident.targets && incident.targets.length > 0 && (
        <section class="card">
          <div class="card-head">
            <h2>관련 대상 프로세스</h2>
          </div>
          <ul class="compact-list">
            {incident.targets.map((t) => (
              <li class="compact-row" key={t.id}>
                <div class="compact-main">
                  <strong>{t.name}</strong>
                  <span class="mono muted small">
                    PID {fmtPid(t.root_pid)} · {fmtGiBFromKiB(t.rss_kib, 2)}
                  </span>
                </div>
                <a
                  href={`#target?id=${encodeURIComponent(t.id)}`}
                  class="btn btn-secondary btn-sm"
                  onClick={(e) => {
                    e.preventDefault();
                    navigate('target', { id: t.id });
                  }}
                >
                  대상 조사
                </a>
              </li>
            ))}
          </ul>
        </section>
      )}

      <section class="card">
        <div class="card-head">
          <h2>알림 전달 기록 ({deliveries.length})</h2>
        </div>
        {deliveries.length === 0 ? (
          <EmptyState title="아직 기록된 알림 전달 내역이 없습니다." />
        ) : (
          <ul class="compact-list">
            {deliveries.map(([key, d]) => (
              <li class="compact-row" key={key}>
                <div class="compact-main">
                  <strong>{d.label || d.channel}</strong>
                  <span class="muted small">{d.detail || d.reason || ''}</span>
                </div>
                <Badge tone={d.status === 'accepted' ? 'ok' : d.status === 'failed' ? 'crit' : 'warn'}>{d.status}</Badge>
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}

export function TargetDetailView() {
  const id = currentRoute.value.params.id || '';
  const [target, setTarget] = useState<TargetDetail | null>(null);
  const [preview, setPreview] = useState<ActionRecord | null>(null);
  const [understood, setUnderstood] = useState(false);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    setPreview(null);
    setUnderstood(false);
    setError('');
    if (!id) return;
    void apiGet<TargetDetail>(`/api/targets/${encodeURIComponent(id)}`)
      .then(setTarget)
      .catch((err) => setError(err instanceof Error ? err.message : '대상을 찾을 수 없습니다.'));
  }, [id]);

  const requestPreview = async () => {
    setBusy(true);
    try {
      const op = await apiPost<ActionRecord>('/api/actions/preview', { target_id: id });
      setPreview(op);
      setUnderstood(false);
    } catch (err) {
      showNotice(err instanceof Error ? err.message : '미리보기 생성 실패', 'crit');
    } finally {
      setBusy(false);
    }
  };

  const executeTermination = async () => {
    if (!preview) return;
    setBusy(true);
    try {
      const op = await apiPost<ActionRecord>(`/api/actions/${encodeURIComponent(preview.id)}/execute`, {
        confirmed: true,
      });
      navigate('action', { id: op.id });
    } catch (err) {
      showNotice(err instanceof Error ? err.message : '종료 요청 실패', 'crit');
    } finally {
      setBusy(false);
    }
  };

  if (error) return <StatusNote tone="crit" text={error} />;
  if (!target) return <StatusNote text="대상 프로세스 정보를 조사하는 중입니다…" />;

  return (
    <div id="target-detail" class="view-stack">
      <div class="view-header">
        <div>
          <a
            href="#workloads"
            class="back-link"
            onClick={(e) => {
              e.preventDefault();
              navigate('workloads');
            }}
          >
            ← 워크로드 목록
          </a>
          <h1>
            {target.name} <span class="mono muted">PID {fmtPid(target.root_pid)}</span>
          </h1>
        </div>
        <Badge tone={target.killable ? 'warn' : 'muted'}>{target.killable ? '종료 가능' : '보호 대상'}</Badge>
      </div>

      <section class="card">
        <dl class="kv-list">
          <div class="kv-item">
            <dt>프로젝트 · 경로</dt>
            <dd class="mono small">
              {target.project || '—'} · {target.cwd || '—'}
            </dd>
          </div>
          <div class="kv-item">
            <dt>메모리 · 프로세스</dt>
            <dd class="mono small">
              RSS {fmtGiBFromKiB(target.rss_kib, 2)} · Swap {fmtGiBFromKiB(target.swap_kib, 2)} · {target.process_count}개 프로세스 · 경과 {fmtDuration(target.age_seconds)}
            </dd>
          </div>
          <div class="kv-item">
            <dt>신원 확인</dt>
            <dd class="small">{target.identity_note}</dd>
          </div>
          {target.member_names && target.member_names.length > 0 && (
            <div class="kv-item">
              <dt>구성 실행 파일</dt>
              <dd class="cell-tags">
                {target.member_names.map((m) => (
                  <Badge key={m} tone="muted">
                    {m}
                  </Badge>
                ))}
              </dd>
            </div>
          )}
        </dl>
      </section>

      {/* Child Process Tree (M2 target-detail children!) */}
      {target.children && target.children.length > 0 && (
        <section class="card">
          <div class="card-head">
            <h2>하위 프로세스 트리 (RSS 상위 {target.children.length}개)</h2>
          </div>
          <div class="table-wrap">
            <table class="data-table">
              <thead>
                <tr>
                  <th>프로세스</th>
                  <th class="num">PID</th>
                  <th class="num">PPID</th>
                  <th class="num">RSS</th>
                  <th class="num">Swap</th>
                  <th class="num">경과</th>
                </tr>
              </thead>
              <tbody>
                {target.children.map((c) => (
                  <tr key={c.pid}>
                    <td><strong>{c.name}</strong></td>
                    <td class="num mono">{fmtPid(c.pid)}</td>
                    <td class="num mono muted">{fmtPid(c.ppid)}</td>
                    <td class="num mono">{fmtGiBFromKiB(c.rss_kib, 2)}</td>
                    <td class="num mono">{fmtGiBFromKiB(c.swap_kib, 2)}</td>
                    <td class="num mono">{fmtDuration(c.age_seconds)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}

      {/* Controlled SIGTERM Preview -> Execute */}
      <section class="card">
        <div class="card-head">
          <h2>프로세스 트리 종료 (1단계: SIGTERM)</h2>
        </div>
        {!target.killable ? (
          <StatusNote tone="neutral" text={target.kill_block_reason || '이 대상은 웹에서 종료할 수 없습니다.'} />
        ) : !preview ? (
          <div class="modal-stack">
            <p class="muted small">{target.impact}</p>
            <p class="muted small">{target.recovery_note}</p>
            <div>
              <button type="button" id="preview-termination" class="btn btn-danger btn-sm" disabled={busy} onClick={() => void requestPreview()}>
                영향 범위 미리보기 생성
              </button>
            </div>
          </div>
        ) : (
          <div class="modal-stack">
            <StatusNote tone="warn" text={preview.message} />
            <label class="toggle-label">
              <input
                type="checkbox"
                id="understand-impact"
                checked={understood}
                onChange={(e) => setUnderstood((e.target as HTMLInputElement).checked)}
              />
              <span>대상 트리({preview.target.process_count}개 프로세스)에 SIGTERM을 보내는 영향을 확인했습니다.</span>
            </label>
            <div class="btn-group">
              <button
                type="button"
                id="execute-termination"
                class="btn btn-danger btn-sm"
                disabled={!understood || busy}
                onClick={() => void executeTermination()}
              >
                SIGTERM 종료 실행
              </button>
              <button type="button" class="btn btn-ghost btn-sm" onClick={() => setPreview(null)}>
                취소
              </button>
            </div>
          </div>
        )}
      </section>
    </div>
  );
}

export function ActionDetailView() {
  const id = currentRoute.value.params.id || '';
  const [record, setRecord] = useState<ActionRecord | null>(null);
  const [error, setError] = useState('');
  const [confirmKill, setConfirmKill] = useState(false);
  const [busy, setBusy] = useState(false);

  const checkStatus = async () => {
    if (!id) return;
    setBusy(true);
    try {
      const res = await apiGet<ActionRecord>(`/api/actions/${encodeURIComponent(id)}`);
      setRecord(res);
      setError('');
    } catch (err) {
      setError(err instanceof Error ? err.message : '조치 상태를 확인하지 못했습니다.');
    } finally {
      setBusy(false);
    }
  };

  useEffect(() => {
    void checkStatus();
  }, [id]);

  // Automatically re-check while termination/escalation is executing or verifying.
  useEffect(() => {
    if (!record || (record.status !== 'executing' && record.status !== 'verifying')) return;
    let cancelled = false;
    const timer = window.setTimeout(() => {
      if (!cancelled) void checkStatus();
    }, 1500);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [record?.status, record?.checked_at, id]);

  const escalateSigkill = async () => {
    setBusy(true);
    try {
      const res = await apiPost<ActionRecord>(`/api/actions/${encodeURIComponent(id)}/escalate`, {
        confirmed: true,
      });
      setRecord(res);
      setConfirmKill(false);
      showNotice(res.message, 'warn');
    } catch (err) {
      showNotice(err instanceof Error ? err.message : '강제 종료(SIGKILL) 실패', 'crit');
    } finally {
      setBusy(false);
    }
  };

  if (error) return <StatusNote tone="crit" text={error} />;
  if (!record) return <StatusNote text="조치 결과를 확인하는 중입니다…" />;

  const canEscalate =
    (record.status === 'remaining' || record.status === 'partial') &&
    record.remaining.length > 0 &&
    !record.escalated_at;

  return (
    <div id="operation-detail" class="view-stack">
      <div class="view-header">
        <div>
          <a
            href="#workloads"
            class="back-link"
            onClick={(e) => {
              e.preventDefault();
              navigate('workloads');
            }}
          >
            ← 워크로드 목록
          </a>
          <h1>종료 조치 결과 · {record.target?.name || id.slice(0, 8)}</h1>
        </div>
        <Badge tone={record.status === 'completed' ? 'ok' : record.status === 'remaining' || record.status === 'partial' ? 'warn' : 'info'}>
          {record.status}
        </Badge>
      </div>

      <section class="card">
        <p>{record.message}</p>
        <dl class="kv-list">
          <div class="kv-item">
            <dt>SIGTERM 전달 PID</dt>
            <dd class="mono small">
              {record.signalled.length > 0 ? `PID: ${record.signalled.map(fmtPid).join(', ')}` : '없음'}
            </dd>
          </div>
          <div class="kv-item">
            <dt>남아 있는 PID</dt>
            <dd class="mono small">
              {record.remaining.length > 0 ? `PID: ${record.remaining.map(fmtPid).join(', ')}` : '없음 (모두 종료)'}
            </dd>
          </div>
          {record.escalated_pids && record.escalated_pids.length > 0 && (
            <div class="kv-item">
              <dt>SIGKILL 전달 PID</dt>
              <dd class="mono small">PID: {record.escalated_pids.map(fmtPid).join(', ')}</dd>
            </div>
          )}
        </dl>
        <div class="btn-group">
          <button type="button" id="check-operation" class="btn btn-secondary btn-sm" disabled={busy} onClick={() => void checkStatus()}>
            상태 다시 확인
          </button>
        </div>
      </section>

      {canEscalate && (
        <section class="card">
          <div class="card-head">
            <h2>2단계 강제 종료 (SIGKILL)</h2>
          </div>
          <div class="modal-stack">
            <p class="muted small">
              SIGTERM 이후에도 종료되지 않고 남아 있는 검증된 PID ({record.remaining.map(fmtPid).join(', ')})에만
              강제 종료(SIGKILL)를 보냅니다.
            </p>
            <label class="toggle-label">
              <input
                type="checkbox"
                id="confirm-sigkill"
                checked={confirmKill}
                onChange={(e) => setConfirmKill((e.target as HTMLInputElement).checked)}
              />
              <span>강제 종료(SIGKILL)는 데이터 저장 없이 즉시 프로세스를 종료함을 이해했습니다.</span>
            </label>
            <div>
              <button
                type="button"
                id="escalate-sigkill"
                class="btn btn-danger btn-sm"
                disabled={!confirmKill || busy}
                onClick={() => void escalateSigkill()}
              >
                남은 프로세스 강제 종료 (SIGKILL)
              </button>
            </div>
          </div>
        </section>
      )}
    </div>
  );
}
