import { useEffect, useState } from 'preact/hooks';
import { GaugeBar, TimeSeriesChart, type SeriesDef } from '../components/Charts';
import { Badge, EmptyState, StatusNote } from '../components/Ui';
import { fmtGiBFromBytes, fmtPercent, fmtRelative } from '../format';
import { disksData, dockerDfData, loadStorageExtras, monitorData, showNotice } from '../store';

const COLORS = ['s-0', 's-1', 's-2', 's-3', 's-4'];

export function StorageView() {
  const [hoverTs, setHoverTs] = useState<number | null>(null);
  const [vhdGuideOpen, setVhdGuideOpen] = useState<boolean>(false);
  const data = disksData.value;
  const dockerDf = dockerDfData.value;
  const host = monitorData.value?.metrics?.host;

  useEffect(() => {
    void loadStorageExtras(false);
  }, []);

  if (!data) {
    return <StatusNote text="스토리지 정보를 불러오는 중입니다…" />;
  }

  const disks = data.disks || [];
  const history = data.history || [];
  const winIds = disks.filter((d) => d.kind === 'windows').map((d) => d.id);
  const wslDisk = disks.find((d) => d.kind === 'wsl');
  const reclaimGiB = wslDisk?.insight?.vhd_reclaim_gib ?? null;
  const wslCfg = host?.wslconfig;
  const hostTotalGiB = host?.memory?.total_bytes ? host.memory.total_bytes / 1024 ** 3 : null;

  const toWindowsVhdPath = (raw?: string | null): string | null => {
    if (!raw) return null;
    const trimmed = raw.trim();
    const mntMatch = trimmed.match(/^\/mnt\/([a-zA-Z])\/(.*)$/);
    if (mntMatch) {
      return `${mntMatch[1].toUpperCase()}:\\${mntMatch[2].replace(/\//g, '\\')}`;
    }
    if (/^[a-zA-Z]:\\/.test(trimmed)) return trimmed;
    return null;
  };
  const defaultDistro = (host?.distros || []).find((d) => d.default && d.vhd_dir) || (host?.distros || []).find((d) => d.vhd_dir);
  const distroVhdPath = defaultDistro?.vhd_dir
    ? defaultDistro.vhd_dir.toLowerCase().endsWith('.vhdx')
      ? defaultDistro.vhd_dir
      : `${defaultDistro.vhd_dir.replace(/[\\/]+$/, '')}\\ext4.vhdx`
    : null;
  const vhdWinPath = toWindowsVhdPath(wslDisk?.vhd?.path) || toWindowsVhdPath(distroVhdPath) || distroVhdPath || '<ext4.vhdx 경로>';

  const wslConfigTips: string[] = [];
  if (wslCfg && wslCfg.present !== null) {
    if (!wslCfg.auto_memory_reclaim || wslCfg.auto_memory_reclaim.toLowerCase() === 'disabled') {
      wslConfigTips.push('autoMemoryReclaim=gradual (또는 dropcache) 설정 시 유휴 캐시 메모리를 Windows로 자동 반환합니다.');
    }
    if ((!wslCfg.sparse_vhd || wslCfg.sparse_vhd.toLowerCase() === 'false') && (reclaimGiB ?? 0) >= 5) {
      wslConfigTips.push('sparseVhd=true 설정 또는 주기적 VHDX 압축으로 미사용 가상 디스크 공간을 회수할 수 있습니다.');
    }
    if (!wslCfg.memory && hostTotalGiB != null && hostTotalGiB >= 16) {
      wslConfigTips.push(`memory 상한이 미지정되어 기본값(호스트 RAM ${Math.round(hostTotalGiB)} GiB의 50%)이 적용됩니다.`);
    }
  }

  const copyVhdCommands = async () => {
    const cmd = [
      '# 1) Windows PowerShell(관리자)에서 WSL 종료',
      'wsl --shutdown',
      '# 2) ext4.vhdx 압축 (Hyper-V 모듈 또는 diskpart)',
      `Optimize-VHD -Path "${vhdWinPath}" -Mode Full`,
    ].join('\n');
    try {
      await navigator.clipboard.writeText(cmd);
      showNotice('VHDX 정리 명령을 클립보드에 복사했습니다.', 'ok');
    } catch {
      showNotice('클립보드 복사를 지원하지 않는 환경입니다.', 'warn');
    }
  };

  const domain: [number, number] =
    history.length >= 2
      ? [history[0].timestamp, history[history.length - 1].timestamp]
      : [Date.now() / 1000 - 86400, Date.now() / 1000];

  const series: SeriesDef[] = winIds.map((did, idx) => ({
    id: did,
    label: `${did} 여유 %`,
    colorClass: COLORS[idx % COLORS.length],
    points: history.map((h) => {
      const found = (h.disks || []).find((d) => d.id === did);
      return { ts: h.timestamp, value: found?.available_percent ?? null };
    }),
  }));

  return (
    <div id="view-storage" class="view-stack">
      <div class="view-header">
        <div>
          <h1>스토리지</h1>
          <p class="muted">
            Windows 드라이브 여유 공간, WSL 가상 디스크(VHDX), 72시간 고갈 예측 및 Docker 디스크 사용량을 확인합니다.
          </p>
        </div>
        <button type="button" class="btn btn-secondary btn-sm" onClick={() => void loadStorageExtras(true)}>
          디스크 다시 측정
        </button>
      </div>

      {/* Responsive single/multi drive grid without awkward blank half or double padding (fixes audit bug #7) */}
      {disks.length === 0 ? (
        <EmptyState title="측정된 디스크가 없습니다." />
      ) : (
        <section class={`disk-grid${disks.length === 1 ? ' is-single' : ''}`}>
          {disks.map((d) => {
            const sevTone = d.severity === 'critical' ? 'crit' : d.severity === 'warning' ? 'warn' : d.status === 'ok' ? 'ok' : 'muted';
            return (
              <article class="card disk-card" key={d.id}>
                <div class="disk-card-head">
                  <div>
                    <strong class="disk-id">{d.name || d.id}</strong>
                    <span class="muted small"> {d.kind === 'wsl' ? 'WSL 가상 디스크' : d.mount || ''}</span>
                  </div>
                  <Badge tone={sevTone}>
                    {d.status !== 'ok'
                      ? '측정 실패'
                      : d.severity === 'critical'
                        ? '위험'
                        : d.severity === 'warning'
                          ? '주의'
                          : d.kind === 'wsl'
                            ? '가상 디스크'
                            : '정상'}
                  </Badge>
                </div>

                {d.status === 'ok' ? (
                  <>
                    <div class="disk-metrics">
                      <span class="disk-free mono">{fmtPercent(d.available_percent, 1)} 여유</span>
                      <span class="mono muted">
                        {fmtGiBFromBytes(d.available_bytes, 1)} / {fmtGiBFromBytes(d.total_bytes, 0)}
                      </span>
                    </div>
                    <GaugeBar percent={d.used_percent} tone={sevTone === 'muted' ? 'accent' : sevTone} label={`${d.id} 사용률`} />
                    <div class="disk-meta-row muted small">
                      <span>사용 {fmtGiBFromBytes(d.used_bytes, 1)}</span>
                      {d.vhd?.file_bytes != null && (
                        <span class="mono">VHDX 크기 {fmtGiBFromBytes(d.vhd.file_bytes, 1)}</span>
                      )}
                      {d.observed_at && <span>측정 {fmtRelative(d.observed_at)}</span>}
                    </div>
                    {d.insight &&
                      (d.insight.hours_to_critical != null ||
                        d.insight.days_to_critical != null ||
                        d.insight.recent_gib_per_hour != null ||
                        d.insight.daily_delta_gib != null ||
                        d.insight.vhd_reclaim_gib != null) && (
                        <div class="disk-forecast">
                          {d.insight.hours_to_critical != null && (
                            <span>
                              약 <strong>{Math.round(d.insight.hours_to_critical)}시간</strong> 내 Critical 도달 예상
                            </span>
                          )}
                          {d.insight.hours_to_critical == null && d.insight.days_to_critical != null && (
                            <span>
                              약 <strong>{d.insight.days_to_critical.toFixed(1)}일</strong> 내 Critical 도달 예상
                            </span>
                          )}
                          {d.insight.recent_gib_per_hour != null && (
                            <span class="mono"> · 최근 변화 {d.insight.recent_gib_per_hour.toFixed(2)} GiB/h</span>
                          )}
                          {d.insight.daily_delta_gib != null && (
                            <span class="mono">
                              {' '}
                              · 일간 변화 {d.insight.daily_delta_gib >= 0 ? '+' : ''}
                              {d.insight.daily_delta_gib.toFixed(1)} GiB
                            </span>
                          )}
                          {d.insight.vhd_reclaim_gib != null && (
                            <span>
                              {' '}
                              · VHDX 회수 가능 약 <strong>{d.insight.vhd_reclaim_gib.toFixed(1)} GiB</strong>
                            </span>
                          )}
                        </div>
                      )}
                  </>
                ) : (
                  <p class="text-warn small">{d.error || '디스크 상태를 읽지 못했습니다.'}</p>
                )}
              </article>
            );
          })}
        </section>
      )}

      {history.length >= 2 && series.length > 0 && (
        <TimeSeriesChart
          id="disk-history-chart"
          title="드라이브별 여유 비율 추이 (14일)"
          unit="%"
          series={series}
          domain={domain}
          thresholds={[
            { value: data.thresholds.warning_free_percent, label: `Warning ${data.thresholds.warning_free_percent}%`, tone: 'warn' },
            { value: data.thresholds.critical_free_percent, label: `Critical ${data.thresholds.critical_free_percent}%`, tone: 'crit' },
          ]}
          hoverTs={hoverTs}
          onHoverTs={setHoverTs}
          formatVal={(v) => `${v.toFixed(1)}%`}
        />
      )}

      <div class="overview-grid">
        <section class="card" id="vhdx-cleanup-guide">
          <div class="card-head">
            <h2>VHDX 정리 방법</h2>
            <div class="btn-group">
              {reclaimGiB != null && <Badge tone="warn">회수 가능 약 {reclaimGiB.toFixed(1)} GiB</Badge>}
              <button
                type="button"
                class="btn btn-ghost btn-sm"
                onClick={() => setVhdGuideOpen(!vhdGuideOpen)}
              >
                {vhdGuideOpen ? '접기' : '절차 보기'}
              </button>
            </div>
          </div>
          <p class="muted small">
            WSL 내부에서 파일을 지워도 Windows의 <code class="mono">ext4.vhdx</code> 파일 크기는 자동으로 줄어들지 않습니다.
            {wslDisk?.vhd?.host_drive ? ` 현재 위치 드라이브: ${wslDisk.vhd.host_drive}` : ''}
          </p>
          {(vhdGuideOpen || (reclaimGiB != null && reclaimGiB >= 5)) && (
            <div class="modal-stack">
              <pre class="code-box mono small">
{`# 1) Windows PowerShell(관리자)에서 WSL 종료
wsl --shutdown
# 2) ext4.vhdx 압축 (Hyper-V 모듈 사용 시)
Optimize-VHD -Path "${vhdWinPath}" -Mode Full
# (Hyper-V 미설치 시 diskpart: select vdisk file="${vhdWinPath}" -> attach vdisk readonly -> compact vdisk -> detach vdisk)`}
              </pre>
              <div>
                <button type="button" class="btn btn-secondary btn-sm" onClick={() => void copyVhdCommands()}>
                  정리 명령 복사
                </button>
              </div>
            </div>
          )}
        </section>

        <section class="card" id="wslconfig-diag">
          <div class="card-head">
            <h2>.wslconfig 최적화 진단</h2>
            {wslCfg?.present === true ? (
              <Badge tone="ok">설정됨</Badge>
            ) : wslCfg?.present === false ? (
              <Badge tone="muted">미생성</Badge>
            ) : (
              <Badge tone="muted">미확인</Badge>
            )}
          </div>
          {wslCfg && wslCfg.present !== null ? (
            <div class="modal-stack">
              <dl class="kv-list">
                <div class="kv-item">
                  <dt>memory / swap</dt>
                  <dd class="mono small">
                    {wslCfg.memory || '기본값 (호스트 50%)'} / {wslCfg.swap || '기본값'}
                  </dd>
                </div>
                <div class="kv-item">
                  <dt>autoMemoryReclaim</dt>
                  <dd class="mono small">{wslCfg.auto_memory_reclaim || '미설정'}</dd>
                </div>
                <div class="kv-item">
                  <dt>sparseVhd</dt>
                  <dd class="mono small">{wslCfg.sparse_vhd || '미설정'}</dd>
                </div>
              </dl>
              {wslConfigTips.length > 0 ? (
                <ul class="banner-list small">
                  {wslConfigTips.map((tip, i) => (
                    <li key={i}>{tip}</li>
                  ))}
                </ul>
              ) : (
                <p class="muted small">주요 메모리·디스크 회수 옵션이 적절히 설정되어 있습니다.</p>
              )}
            </div>
          ) : (
            <p class="muted small">Windows 호스트 스냅샷이 수집되면 .wslconfig 진단이 표시됩니다.</p>
          )}
        </section>
      </div>

      <div class="overview-grid">
        <section class="card">
          <div class="card-head">
            <h2>적용 중인 디스크 임계값</h2>
          </div>
          {data.threshold_lines && data.threshold_lines.length > 0 ? (
            <ul class="compact-list">
              {data.threshold_lines.map((line, i) => (
                <li class="compact-row" key={i}>
                  <span>{line}</span>
                </li>
              ))}
            </ul>
          ) : (
            <EmptyState title="설정된 디스크 임계값 정보가 없습니다." />
          )}
        </section>

        <section class="card">
          <div class="card-head">
            <h2>Docker 디스크 사용량</h2>
            {dockerDf?.checked_at && <span class="muted small">{fmtRelative(dockerDf.checked_at)}</span>}
          </div>
          {!dockerDf ? (
            <StatusNote text="Docker 디스크 사용량을 조회하는 중입니다…" />
          ) : !dockerDf.available ? (
            <EmptyState title="Docker 사용 불가" description={dockerDf.error || 'Docker가 중지되어 있습니다.'} />
          ) : (
            <div class="table-wrap">
              <table class="data-table">
                <thead>
                  <tr>
                    <th>종류</th>
                    <th class="num">전체 / 활성</th>
                    <th class="num">크기</th>
                    <th class="num">회수 가능</th>
                  </tr>
                </thead>
                <tbody>
                  {dockerDf.rows.map((r) => (
                    <tr key={r.Type}>
                      <td><strong>{r.Type}</strong></td>
                      <td class="num mono">{r.TotalCount} / {r.Active}</td>
                      <td class="num mono">{r.Size}</td>
                      <td class="num mono">{r.Reclaimable}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
