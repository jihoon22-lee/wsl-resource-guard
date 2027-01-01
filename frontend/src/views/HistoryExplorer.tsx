import { useEffect, useMemo, useState } from 'preact/hooks';
import { TimeSeriesChart, type SeriesDef, type ThresholdLine } from '../components/Charts';
import { EventStrip, HourMap, markersFor } from '../components/HistoryEvents';
import { HistoryInspector, type Selection } from '../components/HistoryInspector';
import { Badge, StatusNote } from '../components/Ui';
import { fmtGiBFromKiB, fmtPercent, fmtTime, KIB_PER_GIB, severityLabel } from '../format';
import { currentRoute, navigate } from '../router';
import {
  attributionData, historyData, historyRange, incidentsData, loadTimelineData, monitorData,
  timelineIssue, timelineLoading, timelineIncidentsAvailable,
} from '../store';
import type { HistorySample, MetricsData } from '../types';

const RANGES = [
  ['10m', '10분', 15],
  ['1h', '1시간', 60],
  ['3h', '3시간', 60],
  ['12h', '12시간', 120],
  ['24h', '24시간', 300],
  ['7d', '7일', 1800],
  ['14d', '14일', 3600],
] as const;

function buildSeries(samples: HistorySample[], step: number) {
  function points(key: string, edge: 'min' | 'max', raw: (m: MetricsData) => number | undefined | null, scale = 1) {
    return samples.map((s) => {
      const bound = s.bounds?.[key];
      const value = bound ? bound[edge] : raw(s.metrics);
      return {
        ts: bound ? (edge === 'min' ? bound.min_at : bound.max_at) : s.timestamp,
        aggregation: bound && (s.samples ?? 1) > 1 ? edge : undefined,
        value: value == null ? null : value / scale,
        low: bound ? bound.min / scale : undefined,
        high: bound ? bound.max / scale : undefined,
        start: s.bucket_start, end: s.bucket_end, gapBefore: s.gap_before, cadence: s.cadence ?? step,
      };
    });
  }

  const wsl = points('mem_available_kib', 'min', (m) => m.mem_available_kib, KIB_PER_GIB);
  const host = points('host_avail_bytes', 'min', (m) => m.host_memory?.available_bytes, 1024 ** 3);
  const gpu = points('gpu_util', 'max', (m) => m.gpu_summary?.util_percent ?? m.gpu_summary?.utilization_percent);
  const commit = points('host_commit_percent', 'max', (m) => {
    const mem = m.host_memory;
    return mem?.commit_limit_bytes && mem.commit_used_bytes != null
      ? 100 * mem.commit_used_bytes / mem.commit_limit_bytes : null;
  });
  const psi = [
    { id: 'psi-some', label: 'PSI some', colorClass: 's-1', area: true,
      points: points('psi_some_avg60', 'max', (m) => m.psi_some_avg60) },
    { id: 'psi-full', label: 'PSI full', colorClass: 's-3',
      points: points('psi_full_avg60', 'max', (m) => m.psi_full_avg60) },
  ];
  const swap = points('swap_used_kib', 'max', (m) =>
    m.swap_total_kib != null && m.swap_free_kib != null ? Math.max(0, m.swap_total_kib - m.swap_free_kib) : null,
  KIB_PER_GIB);
  return { wsl, host, gpu, psi, swap, commit };
}

function levels(warning: number, critical: number, unit: string, psi = false): ThresholdLine[] {
  const lines: ThresholdLine[] = [];
  if (warning > 0) lines.push({ value: warning, label: `${psi ? 'some ' : ''}주의 ${warning}${unit}`, tone: 'warn' });
  if (critical > 0) lines.push({ value: critical, label: `${psi ? 'full ' : ''}위험 ${critical}${unit}`, tone: 'crit' });
  return lines;
}

function revealChart() {
  requestAnimationFrame(() => document.getElementById('chart-ram')?.scrollIntoView({ block: 'start' }));
}

export function HistoryExplorer() {
  const at = Number(currentRoute.value.params.at);
  const [selection, setSelection] = useState<Selection | null>(null);
  const [hoverTs, setHoverTs] = useState<number | null>(null);
  const [zoom, setZoom] = useState<[number, number] | null>(null);
  const [showHost, setShowHost] = useState(true);
  const range = historyRange.value;
  const samples = historyData.value;
  const attr = attributionData.value;
  const incidents = incidentsData.value?.incidents || [];
  const thresholds = monitorData.value?.thresholds || {};
  const step = RANGES.find(([key]) => key === range)?.[2] ?? 60;
  const legacy = !!samples[0]?.legacy_aggregate;
  const aggregated = legacy || samples.some((s) => (s.samples ?? 1) > 1);
  const restarts = samples.filter((s) => s.gap_reason === 'boot').length;
  const gaps = samples.filter((s) => s.gap_before && s.gap_reason !== 'boot').length;

  useEffect(() => {
    if (Number.isFinite(at) && at > 0) {
      const age = Date.now() / 1000 - at;
      const r = age < 3 * 3600 ? '3h' : age < 86400 ? '24h' : age < 7 * 86400 ? '7d' : '14d';
      void loadTimelineData(r);
      setZoom(null);
      setSelection({ at });
      revealChart();
    }
  }, [at]);

  useEffect(() => {
    if (selection || zoom) return;
    const timer = window.setInterval(() => {
      if (!document.hidden && !timelineLoading.value) void loadTimelineData(range);
    }, range === '10m' ? 15000 : 60000);
    return () => window.clearInterval(timer);
  }, [range, selection, zoom]);

  const dismiss = () => {
    if (currentRoute.value.params.at) navigate('timeline', { tab: 'charts' });
    setHoverTs(null);
    setSelection(null);
  };
  const resume = (r = range) => {
    dismiss();
    setZoom(null);
    void loadTimelineData(r);
  };
  const pin = (timestamp: number) => {
    setHoverTs(null);
    setSelection({ at: timestamp });
    if (zoom && (timestamp < zoom[0] || timestamp > zoom[1])) setZoom(null);
  };
  const pinFromList = (timestamp: number) => {
    pin(timestamp);
    revealChart();
  };
  const chooseRange = (start: number, end: number) => {
    setHoverTs(null);
    setSelection({ start, end });
  };
  const pinned = selection && 'at' in selection ? selection.at : null;

  const first = samples[0]?.bucket_start ?? samples[0]?.timestamp ?? (Date.now() / 1000 - 3600);
  const last = samples.at(-1)?.timestamp ?? Date.now() / 1000;
  const full: [number, number] = [first, Math.max(first + 1, last)];
  const domain = zoom || full;
  const series = useMemo(() => buildSeries(samples, step), [samples, step]);
  const host = series.host.some((p) => p.value != null);
  const gpu = series.gpu.some((p) => p.value != null);
  const commit = series.commit.some((p) => p.value != null);
  const lines = useMemo(() => {
    const ram: SeriesDef[] = [
      { id: 'wsl-ram', label: 'WSL', colorClass: 's-0', area: true, points: series.wsl },
    ];
    if (showHost && host) ram.push({ id: 'host-ram', label: 'Windows', colorClass: 's-2', dashed: true, points: series.host });
    return {
      ram,
      swap: [{ id: 'swap-used', label: '사용량', colorClass: 's-4', area: true, points: series.swap }],
      commit: [{ id: 'commit', label: '커밋', colorClass: 's-2', points: series.commit }],
      gpu: [{ id: 'gpu', label: 'GPU', colorClass: 's-5', area: true, points: series.gpu }],
    };
  }, [series, showHost, host]);

  const projects = useMemo(() => {
    if (!attr) return [];
    const gaps = samples.filter((r) => r.gap_before).map((r) => r.bucket_start ?? r.timestamp);
    return attr.keys.map((key, idx) => ({
      id: 'attr-' + key, label: key, colorClass: 's-' + (idx % 8),
      points: attr.rows.map((r, i) => ({
        ts: r.timestamp, cadence: step,
        gapBefore: i > 0 && gaps.some((g) => g > attr.rows[i-1].timestamp && g <= r.timestamp),
        value: typeof r.projects?.[key] === 'number' ? r.projects[key] / KIB_PER_GIB : 0,
      })),
    }));
  }, [attr, samples, step]);
  const markers = useMemo(() => markersFor(samples, incidents, domain), [samples, incidents, domain[0], domain[1]]);
  const selectedRange: [number, number] | null = selection && 'start' in selection
    ? [selection.start, selection.end] : null;
  const shared = { domain, hoverTs, onHoverTs: setHoverTs, onZoomRange: legacy ? undefined : chooseRange,
    onPin: legacy ? undefined : pin, pinnedTs: pinned, markers, selectedRange };
  const gib = (v: number) => v.toFixed(2) + ' GiB';
  const subset = samples.filter((s) => s.timestamp >= domain[0] && (s.bucket_start ?? s.timestamp) <= domain[1]);
  const onlyRecent = range === '10m';

  return (
    <div class="view-stack">
      <div class="chart-controls">
        <div class="btn-group" role="group" aria-label="조회 기간">
          {RANGES.map(([key, label]) => (
            <button key={key} type="button" class={`btn btn-sm ${range === key ? 'btn-primary' : 'btn-secondary'}`}
              aria-pressed={range === key} onClick={() => resume(key)}>{label}</button>
          ))}
        </div>
        <div class="btn-group">
          {(host || gpu || commit) && <button class="btn btn-sm btn-secondary" aria-pressed={showHost}
            onClick={() => setShowHost(!showHost)}>Windows · GPU {showHost ? '숨기기' : '표시'}</button>}
          {zoom && <button class="btn btn-sm btn-secondary" onClick={() => setZoom(null)}>확대 초기화</button>}
          <button class="btn btn-sm btn-secondary" disabled={legacy || !samples.length || domain[1] - domain[0] > 14 * 86400}
            onClick={() => { chooseRange(...domain); revealChart(); }}>구간 분석</button>
        </div>
      </div>
      {timelineIssue.value && <StatusNote tone="warn" text={timelineIssue.value} />}
      <div class="chart-context">
        <span>{timelineLoading.value ? '불러오는 중…' : selection ? '선택 고정' : zoom ? '확대 중' : '자동 갱신'}</span>
        <span>{legacy ? '이전 형식의 구간 집계 · 극값 발생 시각 미제공' : onlyRecent ? '최근 10분 · 수집 주기별 표본' : aggregated ? '음영은 구간 최저~최고 · RAM은 최저점, 나머지는 최고점의 실제 시각' : '정기 관측 표본'}</span>
        {!legacy && <span>클릭·탭으로 시점 고정 · 드래그로 구간 선택</span>}
      </div>
      {!samples.length && !timelineLoading.value && <StatusNote text={onlyRecent ? '최근 표본이 없습니다. 새 Guard가 수집 중인지 확인하세요.' : '이 기간에 관측된 이력이 없습니다.'} />}
      {gaps + restarts > 0 && <StatusNote text={`관측 공백 ${gaps}회 · 부팅 경계 ${restarts}회 · 경계 양쪽의 값을 이어 그리지 않습니다.`} />}
      <div class={`history-grid${selection ? ' is-inspecting' : ''}`}>
        <div class="history-plots">
          {!legacy && <EventStrip markers={markers} pin={pinFromList} />}
          <TimeSeriesChart {...shared} id="chart-ram" title="가용 RAM" unit="GiB" series={lines.ram}
            thresholds={levels(thresholds.warning_available_gib, thresholds.critical_available_gib, ' GiB')} formatVal={gib} />
          <TimeSeriesChart {...shared} id="chart-psi" title="메모리 압력 · 60초 평균" unit="%" series={series.psi}
            thresholds={levels(thresholds.warning_psi_some_avg60, thresholds.critical_psi_full_avg60, '%', true)} formatVal={fmtPercent} />
          <TimeSeriesChart {...shared} id="chart-swap" title="Swap 사용량" unit="GiB" formatVal={gib}
            series={lines.swap} />
          {showHost && commit && <TimeSeriesChart {...shared} id="chart-commit" title="Windows 커밋 사용률" unit="%" formatVal={fmtPercent}
            series={lines.commit} />}
          {showHost && gpu && <TimeSeriesChart {...shared} id="chart-gpu" title="GPU 사용률" unit="%" formatVal={fmtPercent}
            series={lines.gpu} />}
          {!!projects.length && <TimeSeriesChart {...shared} id="chart-attribution" title={aggregated ? '프로젝트별 RSS · 구간 평균' : '프로젝트별 RSS'} unit="GiB"
            series={projects} stacked formatVal={gib} />}
          {!!projects.length && aggregated && <span class="small muted">구간 평균에서는 짧은 급증이 작게 보일 수 있습니다. 시점을 고정해 당시 점유량을 확인하세요.</span>}
          {step >= 120 && !legacy && <HourMap countsAvailable={timelineIncidentsAvailable.value} samples={samples} incidents={incidents} pin={pinFromList} />}
        </div>
        {selection && <HistoryInspector selection={selection} pin={pin} close={() => resume()} incidents={incidents}
          dismiss={zoom ? dismiss : undefined} zoom={(a, b) => setZoom([a, b])} />}
      </div>
      {subset.length > 0 && (
        <section class="card">
          <div class="card-head">
            <h2>{aggregated ? '최근 집계 구간' : '최근 표본'}</h2>
            <span class="small muted">{legacy ? '이전 형식의 대표값입니다.' : '각 값을 누르면 해당 표본으로 이동합니다.'}</span>
          </div>
          <div class="table-wrap">
            <table class="data-table sample-list">
              <thead><tr>
                <th>{aggregated ? '관측 구간' : '시각'}</th><th>상태</th>
                <th class="num">가용 RAM{aggregated && ' 최저'}</th>
                <th class="num">PSI some{aggregated && ' 최고'}</th>
                <th class="num">PSI full{aggregated && ' 최고'}</th><th>사유</th>
              </tr></thead>
              <tbody>
                {subset.slice(-20).reverse().map((s) => (
                  <tr key={s.timestamp}>
                    <td class="mono small">{fmtTime(s.bucket_start ?? s.timestamp, true)}
                      {s.bucket_start != null && s.bucket_start !== s.timestamp && ' – ' + fmtTime(s.timestamp)}</td>
                    <td><Badge tone={s.severity}>{severityLabel(s.severity)}</Badge></td>
                    {(['mem_available_kib', 'psi_some_avg60', 'psi_full_avg60'] as const).map((key) => {
                      const value = s.metrics[key];
                      const ramMetric = key === 'mem_available_kib';
                      const ts = s.bounds?.[key]?.[ramMetric ? 'min_at' : 'max_at'] ?? s.timestamp;
                      const label = ramMetric ? '가용 RAM' : key === 'psi_some_avg60' ? 'PSI some' : 'PSI full';
                      const caption = label + (aggregated ? ramMetric ? ' 최저' : ' 최고' : '');
                      const formatted = ramMetric ? fmtGiBFromKiB(value) : fmtPercent(value, 2);
                      return <td key={key} class="num mono">
                        <span class="sample-label">{caption}</span>
                        {legacy || value == null ? formatted :
                          <button class="btn btn-ghost btn-sm metric-link" onClick={() => pinFromList(ts)}
                            aria-label={`${caption} ${formatted} · ${fmtTime(ts)}`}>
                            {formatted}
                            {aggregated && <small>{fmtTime(ts)}</small>}
                          </button>}
                      </td>;
                    })}
                    <td class="small sample-reason">{s.reasons?.join(' · ') || '—'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}
    </div>
  );
}
