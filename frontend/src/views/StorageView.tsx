import { useEffect, useState } from 'preact/hooks';
import { GaugeBar, TimeSeriesChart, type SeriesDef } from '../components/Charts';
import { Badge, EmptyState, StatusNote } from '../components/Ui';
import { fmtGiBFromBytes, fmtPercent, fmtRelative } from '../format';
import { disksData, dockerDfData, loadStorageExtras } from '../store';

const COLORS = ['s-0', 's-1', 's-2', 's-3', 's-4'];

export function StorageView() {
  const [hoverTs, setHoverTs] = useState<number | null>(null);
  const data = disksData.value;
  const dockerDf = dockerDfData.value;

  useEffect(() => {
    void loadStorageExtras(false);
  }, []);

  if (!data) {
    return <StatusNote text="스토리지 정보를 불러오는 중입니다…" />;
  }

  const disks = data.disks || [];
  const history = data.history || [];
  const winIds = disks.filter((d) => d.kind === 'windows').map((d) => d.id);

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
                    {d.insight && (d.insight.hours_to_critical != null || d.insight.recent_gib_per_hour != null) && (
                      <div class="disk-forecast">
                        {d.insight.hours_to_critical != null && (
                          <span>
                            약 <strong>{Math.round(d.insight.hours_to_critical)}시간</strong> 내 Critical 도달 예상
                          </span>
                        )}
                        {d.insight.recent_gib_per_hour != null && (
                          <span class="mono"> · 최근 변화 {d.insight.recent_gib_per_hour.toFixed(2)} GiB/h</span>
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
