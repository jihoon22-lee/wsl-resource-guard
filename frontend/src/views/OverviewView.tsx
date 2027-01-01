import { useState } from 'preact/hooks';
import { apiPost } from '../api';
import { GaugeBar } from '../components/Charts';
import { WatchList } from '../components/WatchList';
import { Badge, EmptyState, StatusNote } from '../components/Ui';
import {
  fmtGiBFromBytes,
  fmtGiBFromKiB,
  fmtMiB,
  fmtPercent,
  fmtRelative,
  KIB_PER_GIB,
  serviceStateInfo,
  severityLabel,
} from '../format';
import { navigate } from '../router';
import { disksData, incidentsData, monitorData, refreshCore, servicesData, showNotice } from '../store';

export function OverviewView() {
  const mon = monitorData.value;
  const svcs = servicesData.value?.services || [];
  const disks = disksData.value?.disks || mon?.metrics?.disks || [];
  const incidents = incidentsData.value?.incidents || [];
  const [snoozeOpen, setSnoozeOpen] = useState(false);

  if (!mon) {
    return <StatusNote text="자원 상태를 불러오는 중입니다…" />;
  }

  const m = mon.metrics || {};
  const totalRam = m.mem_total_kib || 0;
  const availRam = m.mem_available_kib ?? 0;
  const usedRam = Math.max(0, totalRam - availRam);
  const ramPct = totalRam > 0 ? (usedRam / totalRam) * 100 : 0;

  const swapTotal = m.swap_total_kib || 0;
  const swapUsed = Math.max(0, swapTotal - (m.swap_free_kib ?? swapTotal));
  const swapPct = swapTotal > 0 ? (swapUsed / swapTotal) * 100 : 0;

  const psiSome = m.psi_some_avg60;
  const psiFull = m.psi_full_avg60;

  const host = m.host;
  const hostMem = host?.memory;
  const hostTotal = hostMem?.total_bytes || 0;
  const hostAvail = hostMem?.available_bytes ?? null;
  const hostUsed = hostTotal > 0 && hostAvail != null ? Math.max(0, hostTotal - hostAvail) : null;
  const hostPct = hostTotal > 0 && hostUsed != null ? (hostUsed / hostTotal) * 100 : null;
  const commitUsed = hostMem?.commit_used_bytes;
  const commitLimit = hostMem?.commit_limit_bytes;
  const commitPct = commitLimit && commitUsed != null ? (commitUsed / commitLimit) * 100 : null;

  const gpuDevices = m.gpu?.devices || host?.gpu?.devices || [];
  const primaryGpu = gpuDevices[0];
  const gpuUtil = primaryGpu?.util_percent ?? primaryGpu?.utilization_percent ?? null;
  const gpuUsedMiB =
    primaryGpu?.memory_used_mib ??
    (primaryGpu?.memory_used_bytes != null ? primaryGpu.memory_used_bytes / 1024 ** 2 : null);
  const gpuTotalMiB =
    primaryGpu?.memory_total_mib ??
    (primaryGpu?.memory_total_bytes != null ? primaryGpu.memory_total_bytes / 1024 ** 2 : null);

  const winDisks = disks.filter((d) => d.kind === 'windows' && d.status === 'ok');
  const lowestDisk = winDisks.length
    ? winDisks.reduce((a, b) => ((a.available_percent ?? 100) <= (b.available_percent ?? 100) ? a : b))
    : null;
  const urgentDisks = winDisks.filter((d) => d.insight?.hours_to_critical != null && d.insight.hours_to_critical <= 72);

  const activeIncidents = incidents.filter((i) => i.state !== 'resolved');
  const appServices = svcs.filter((s) => s.category === 'app');
  const problemServices = appServices.filter(
    (s) =>
      s.state === 'failed' ||
      s.state === 'degraded' ||
      s.state === 'missing' ||
      s.state === 'unknown' ||
      Boolean(s.error) ||
      Boolean(s.drift) ||
      (s.autostart && s.state !== 'active') ||
      (s.state === 'active' && s.health && s.health.ok !== true)
  );
  const runningApps = appServices.filter((s) => s.state === 'active').length;

  const staleAfter = mon.stale_after_seconds || 60;
  const isStale = !mon.daemon_updated_at || Date.now() / 1000 - mon.daemon_updated_at > staleAfter;
  const snoozeActive = Boolean(mon.snooze_until && mon.snooze_until > Date.now() / 1000);

  const handleSnooze = async (minutes: number) => {
    try {
      const res = await apiPost<{ message: string }>('/api/alerts/snooze', { minutes });
      showNotice(res.message, 'ok');
      setSnoozeOpen(false);
      await refreshCore(false);
    } catch (err) {
      showNotice(err instanceof Error ? err.message : '일시 정지 실패', 'crit');
    }
  };

  const ramTone = mon.severity === 'critical' ? 'crit' : mon.severity === 'warning' ? 'warn' : ramPct >= 80 ? 'warn' : 'ok';
  const critPsiFull = mon.thresholds?.critical_psi_full_avg60 ?? 10;
  const warnPsiSome = mon.thresholds?.warning_psi_some_avg60 ?? 2;
  const psiTone = (psiFull ?? 0) >= critPsiFull ? 'crit' : (psiSome ?? 0) >= warnPsiSome ? 'warn' : 'ok';
  const gmailPolicy = mon.alerts?.gmail_policy;
  const gmailBuffered = gmailPolicy?.buffered_count ?? 0;
  const gmailDailyLimit = gmailPolicy?.daily_limit ?? 6;
  const gmailSentCount = gmailPolicy?.sent_count ?? 0;
  const gmailCapReached = Boolean(gmailPolicy && gmailDailyLimit > 0 && gmailSentCount >= gmailDailyLimit);
  const memDiag = mon.memory_diagnosis;

  return (
    <div id="view-overview" class="view-stack">
      {/* Compact left-aligned status strip (fixes audit bug #6) */}
      <section class="status-strip-bar">
        <div class="status-strip-main">
          <Badge tone={mon.severity}>{severityLabel(mon.severity)}</Badge>
          <span class="status-strip-text">
            {isStale
              ? `감시 샘플이 오래됐습니다 (${fmtRelative(mon.daemon_updated_at)})`
              : `최근 수집 ${fmtRelative(mon.daemon_updated_at)}`}
          </span>
          {snoozeActive && (
            <Badge tone="info">재알림 일시 정지 중</Badge>
          )}
          {gmailCapReached && (
            <Badge tone="warn">
              Gmail 일일 상한 ({gmailSentCount}/{gmailDailyLimit})
            </Badge>
          )}
          {!gmailCapReached && gmailBuffered > 0 && (
            <Badge tone="info">Gmail 요약 대기 {gmailBuffered}건</Badge>
          )}
        </div>
        <div class="status-strip-actions">
          <button type="button" class="btn btn-ghost btn-sm" onClick={() => setSnoozeOpen(!snoozeOpen)}>
            {snoozeActive ? '재알림 정지 관리' : '재알림 일시 정지'}
          </button>
        </div>
      </section>

      {snoozeOpen && (
        <section class="card snooze-panel">
          <div class="snooze-row">
            <span class="muted">재알림 일시 정지 (새 경보와 위험도 상승은 계속 알립니다):</span>
            <div class="btn-group">
              {[60, 240, 480, 1440].map((min) => (
                <button key={min} type="button" class="btn btn-secondary btn-sm" onClick={() => void handleSnooze(min)}>
                  {min >= 60 ? `${min / 60}시간` : `${min}분`}
                </button>
              ))}
              {snoozeActive && (
                <button type="button" class="btn btn-ghost btn-sm" onClick={() => void handleSnooze(0)}>
                  해제
                </button>
              )}
            </div>
          </div>
        </section>
      )}

      {/* Active alert / forecast / leak / memory correlation banners */}
      {(mon.severity !== 'normal' || activeIncidents.length > 0 || urgentDisks.length > 0 || (mon.leaks && mon.leaks.length > 0) || Boolean(memDiag)) && (
        <section class="banner-stack">
          {memDiag && (
            <div class="alert-banner tone-info" id="memory-diagnosis-banner">
              <div class="alert-banner-head">
                <strong>{memDiag.title || 'Windows↔WSL 메모리 상관 진단'}</strong>
                <a
                  href="#storage"
                  class="btn btn-sm btn-secondary"
                  onClick={(e) => {
                    e.preventDefault();
                    navigate('storage');
                  }}
                >
                  .wslconfig 확인
                </a>
              </div>
              <div>{memDiag.detail}</div>
              {memDiag.hint && <div class="muted small">{memDiag.hint}</div>}
            </div>
          )}
          {(mon.reasons.length > 0 || mon.pending_reasons.length > 0) && (
            <div class={`alert-banner tone-${mon.severity === 'critical' ? 'crit' : 'warn'}`}>
              <div class="alert-banner-head">
                <strong>{mon.severity === 'critical' ? '즉시 확인이 필요한 자원 경보' : '자원 주의 상태'}</strong>
                {activeIncidents.length > 0 && (
                  <a
                    href={`#incident?id=${encodeURIComponent(activeIncidents[0].id)}`}
                    class="btn btn-sm btn-secondary"
                    onClick={(e) => {
                      e.preventDefault();
                      navigate('incident', { id: activeIncidents[0].id });
                    }}
                  >
                    사건 상세 ({activeIncidents.length})
                  </a>
                )}
              </div>
              <ul class="banner-list">
                {mon.reasons.map((r, i) => (
                  <li key={`r-${i}`}>{r}</li>
                ))}
                {mon.pending_reasons.map((r, i) => (
                  <li key={`p-${i}`} class="muted">관찰 중: {r}</li>
                ))}
              </ul>
            </div>
          )}

          {urgentDisks.map((d) => (
            <div key={d.id} class="alert-banner tone-warn">
              <div class="alert-banner-head">
                <strong>
                  디스크 {d.id} 약 {Math.round(d.insight?.hours_to_critical ?? 0)}시간 내 Critical 도달 예상
                </strong>
                <a
                  href="#storage"
                  class="btn btn-sm btn-secondary"
                  onClick={(e) => {
                    e.preventDefault();
                    navigate('storage');
                  }}
                >
                  스토리지 보기
                </a>
              </div>
              <div class="muted">
                남은 여유 {fmtPercent(d.available_percent)} ({fmtGiBFromBytes(d.available_bytes)})
                {d.insight?.recent_gib_per_hour != null && ` · 최근 감소 속도 ${d.insight.recent_gib_per_hour.toFixed(1)} GiB/h`}
              </div>
            </div>
          ))}

          {(mon.leaks || []).map((leak) => (
            <div key={leak.id} class="alert-banner tone-warn">
              <strong>메모리 지속 증가 감지 · {leak.name}</strong>
              <span class="muted">
                최근 {leak.hours}시간 동안 {fmtGiBFromBytes(leak.from_bytes)} → {fmtGiBFromBytes(leak.to_bytes)}
              </span>
            </div>
          ))}
        </section>
      )}

      {/* KPI Grid — ALWAYS first on desktop & mobile (fixes audit bug #1) */}
      <section class="kpi-grid" aria-label="핵심 지표">
        <article class="kpi-card metric">
          <div class="kpi-head">
            <span class="kpi-label">WSL RAM</span>
            <span class="mono kpi-sub">{fmtPercent(ramPct, 0)} 사용</span>
          </div>
          <div class="kpi-value mono">{fmtGiBFromKiB(availRam, 1)} <span class="kpi-unit">여유</span></div>
          <GaugeBar percent={ramPct} tone={ramTone} label={`WSL RAM ${ramPct.toFixed(0)}% 사용`} />
          <div class="kpi-foot mono">
            {fmtGiBFromKiB(usedRam, 1)} / {fmtGiBFromKiB(totalRam, 1)}
            {mon.thresholds?.warning_available_gib ? ` · 주의 < ${mon.thresholds.warning_available_gib} GiB` : ''}
          </div>
        </article>

        <article class="kpi-card metric">
          <div class="kpi-head">
            <span class="kpi-label">Swap · PSI 압력</span>
            <Badge tone={psiTone}>PSI {psiSome != null ? `${psiSome.toFixed(1)}%` : '미확인'}</Badge>
          </div>
          <div class="kpi-value mono">{fmtGiBFromKiB(swapUsed, 1)} <span class="kpi-unit">/ {fmtGiBFromKiB(swapTotal, 1)}</span></div>
          <GaugeBar percent={swapPct} tone={swapPct > 60 ? 'warn' : 'accent'} label={`Swap ${swapPct.toFixed(0)}%`} />
          <div class="kpi-foot mono">
            some {psiSome != null ? `${psiSome.toFixed(2)}%` : '—'} · full {psiFull != null ? `${psiFull.toFixed(2)}%` : '—'}
          </div>
        </article>

        <article class="kpi-card metric" id="overview-host">
          <div class="kpi-head">
            <span class="kpi-label">Windows 호스트</span>
            <Badge tone={host?.status === 'ok' ? 'ok' : 'muted'}>
              {host?.source === 'windows-agent' ? 'Agent' : host?.status === 'ok' ? '호스트' : '미수집'}
            </Badge>
          </div>
          {host?.status === 'ok' ? (
            <>
              <div class="kpi-value mono">{fmtGiBFromBytes(hostAvail, 1)} <span class="kpi-unit">여유</span></div>
              {hostPct != null && <GaugeBar percent={hostPct} tone={hostPct > 88 ? 'warn' : 'ok'} label="Windows RAM" />}
              <div class="kpi-foot mono">
                총 {fmtGiBFromBytes(hostMem?.total_bytes, 0)}
                {m.vmmem_bytes != null && ` · vmmem ${fmtGiBFromBytes(m.vmmem_bytes, 1)}`}
              </div>
              <div class="kpi-foot mono">
                커밋{hostMem?.commit_source === 'estimate' ? ' 추정' : ''} {commitPct == null ? '미관측' :
                  `${fmtPercent(commitPct)} · ${fmtGiBFromBytes(commitUsed)} / ${fmtGiBFromBytes(commitLimit)}`}
                {hostMem?.commit_peak_bytes != null && <div>부팅 후 최고 {fmtGiBFromBytes(hostMem.commit_peak_bytes)}</div>}
              </div>
            </>
          ) : (
            <>
              <div class="kpi-value muted">—</div>
              <div class="kpi-foot muted">{host?.error || 'Windows 호스트 정보 대기 중'}</div>
            </>
          )}
        </article>

        {primaryGpu && (
          <article class="kpi-card metric">
            <div class="kpi-head">
              <span class="kpi-label">GPU · {primaryGpu.name}</span>
              {primaryGpu.temperature_c != null && <span class="mono kpi-sub">{primaryGpu.temperature_c}°C</span>}
            </div>
            <div class="kpi-value mono">
              {gpuUtil != null ? `${Math.round(gpuUtil)}%` : '—'}{' '}
              <span class="kpi-unit">사용률</span>
            </div>
            <GaugeBar
              percent={gpuTotalMiB && gpuUsedMiB != null ? (gpuUsedMiB / gpuTotalMiB) * 100 : gpuUtil}
              tone="accent"
              label="GPU VRAM"
            />
            <div class="kpi-foot mono">
              VRAM {fmtMiB(gpuUsedMiB)} / {fmtMiB(gpuTotalMiB)}
            </div>
          </article>
        )}

        <article class="kpi-card metric">
          <div class="kpi-head">
            <span class="kpi-label">디스크 최저 여유</span>
            {lowestDisk && <Badge tone={lowestDisk.severity === 'critical' ? 'crit' : lowestDisk.severity === 'warning' ? 'warn' : 'ok'}>{lowestDisk.id}</Badge>}
          </div>
          {lowestDisk ? (
            <>
              <div class="kpi-value mono">{fmtPercent(lowestDisk.available_percent, 1)} <span class="kpi-unit">여유</span></div>
              <GaugeBar
                percent={lowestDisk.used_percent}
                tone={lowestDisk.severity === 'critical' ? 'crit' : lowestDisk.severity === 'warning' ? 'warn' : 'ok'}
                label={`${lowestDisk.id} 사용률`}
              />
              <div class="kpi-foot mono">
                {fmtGiBFromBytes(lowestDisk.available_bytes, 1)} / {fmtGiBFromBytes(lowestDisk.total_bytes, 0)}
              </div>
            </>
          ) : (
            <div class="kpi-foot muted">디스크 측정 대기 중</div>
          )}
        </article>

        <article class="kpi-card metric">
          <div class="kpi-head">
            <span class="kpi-label">LLM 세션 · MCP</span>
            <a
              href="#workloads"
              class="kpi-link"
              onClick={(e) => {
                e.preventDefault();
                navigate('workloads');
              }}
            >
              전체 보기 →
            </a>
          </div>
          <div class="kpi-value mono">
            {mon.sessions.length} <span class="kpi-unit">세션</span> · {mon.mcp_count} <span class="kpi-unit">MCP</span>
          </div>
          <div class="kpi-foot mono">
            MCP 합계 {fmtGiBFromKiB(mon.mcp_rss_kib, 2)} ({mon.mcp_process_count}개 프로세스)
          </div>
        </article>

        <article class="kpi-card metric">
          <div class="kpi-head">
            <span class="kpi-label">관리 서비스</span>
            <a
              href="#services"
              class="kpi-link"
              onClick={(e) => {
                e.preventDefault();
                navigate('services');
              }}
            >
              관리 →
            </a>
          </div>
          <div class="kpi-value mono">
            {runningApps} <span class="kpi-unit">/ {appServices.length} 앱 실행</span>
          </div>
          <div class="kpi-foot">
            {problemServices.length > 0 ? (
              <Badge tone="warn">확인 필요 {problemServices.length}개</Badge>
            ) : (
              <span class="muted">모든 등록 앱 정상</span>
            )}
          </div>
        </article>
      </section>

      <WatchList />
      {/* Two-column operational overview */}
      <div class="overview-grid">
        <section class="card">
          <div class="card-head">
            <h2>메모리 상위 워크로드</h2>
            <a
              href="#workloads"
              class="btn btn-ghost btn-sm"
              onClick={(e) => {
                e.preventDefault();
                navigate('workloads');
              }}
            >
              워크로드 →
            </a>
          </div>
          {mon.top.length === 0 ? (
            <EmptyState title="감지된 에이전트·프로젝트 워크로드가 없습니다." />
          ) : (
            <div class="rank-list">
              {mon.top.slice(0, 6).map((row) => {
                const maxRss = Math.max(KIB_PER_GIB, mon.top[0]?.rss_kib || KIB_PER_GIB);
                const pct = Math.min(100, (row.rss_kib / maxRss) * 100);
                return (
                  <div class="rank-item" key={`${row.project}-${row.root_pid}`}>
                    <div class="rank-row">
                      <span class="rank-name">
                        <strong>{row.project}</strong> <span class="muted">{row.provider}</span>
                      </span>
                      <span class="mono">{fmtGiBFromKiB(row.rss_kib, 2)}</span>
                    </div>
                    <GaugeBar percent={pct} tone="accent" label={row.project} />
                  </div>
                );
              })}
            </div>
          )}
        </section>

        <section class="card">
          <div class="card-head">
            <h2>서비스 상태 요약</h2>
            <a
              href="#services"
              class="btn btn-ghost btn-sm"
              onClick={(e) => {
                e.preventDefault();
                navigate('services');
              }}
            >
              서비스 →
            </a>
          </div>
          {appServices.length === 0 ? (
            <EmptyState title="등록된 앱 서비스가 없습니다." />
          ) : (
            <ul class="compact-list">
              {appServices.slice(0, 6).map((s) => {
                const st = serviceStateInfo(s.state);
                return (
                  <li class="compact-row" key={s.id}>
                    <div class="compact-main">
                      <strong>{s.name}</strong>
                      <span class="muted small">{s.detail}</span>
                      {s.error && <span class="text-crit small">{s.error}</span>}
                    </div>
                    <div class="compact-meta">
                      {s.memory_bytes != null && <span class="mono small">{fmtGiBFromBytes(s.memory_bytes, 2)}</span>}
                      <Badge tone={s.health && s.health.ok === false ? 'warn' : st.tone}>
                        {s.health && s.health.ok === false ? `HTTP ${s.health.status || '오류'}` : st.label}
                      </Badge>
                    </div>
                  </li>
                );
              })}
            </ul>
          )}
        </section>
      </div>

      {/* Windows Host detail card when available */}
      {host?.status === 'ok' && ((host.processes && host.processes.length > 0) || (host.distros && host.distros.length > 0)) && (
        <section class="card">
          <div class="card-head">
            <h2>Windows 호스트 상세</h2>
            <span class="muted small">
              {host.source === 'windows-agent' ? '네이티브 Windows 에이전트 수집' : 'PowerShell 브리지 수집'} ·{' '}
              {fmtRelative(host.observed_at)}
            </span>
          </div>
          <div class="host-detail-grid">
            {host.processes && host.processes.length > 0 && (
              <div>
                <h3 class="sub-heading">상위 Windows 프로세스</h3>
                <div class="small muted">{host.processes.some((p) => p.private_working_set_bytes != null)
                  ? '전용 작업 집합 순 · 전용 / 전체' : '전체 작업 집합 순 · 전용 값 미제공'}</div>
                <ul class="compact-list">
                  {host.processes.slice(0, 8).map((p, idx) => (
                    <li class="compact-row" key={`${p.name}-${idx}`}>
                      <span>{p.name}</span>
                      <span class="mono small">{fmtGiBFromBytes(p.private_working_set_bytes, 2)} / {fmtGiBFromBytes(p.working_set_bytes, 2)}</span>
                    </li>
                  ))}
                </ul>
              </div>
            )}
            {host.distros && host.distros.length > 0 && (
              <div>
                <h3 class="sub-heading">WSL 배포판</h3>
                <ul class="compact-list">
                  {host.distros.map((d) => (
                    <li class="compact-row" key={d.name}>
                      <span>
                        {d.name} {d.default ? <Badge tone="info">기본</Badge> : null}
                      </span>
                      <Badge tone={d.state?.toLowerCase() === 'running' ? 'ok' : 'muted'}>{d.state || '—'}</Badge>
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </div>
        </section>
      )}
    </div>
  );
}
