import { signal } from '@preact/signals';
import { apiGet, ApiError, setCsrfToken } from './api';
import type {
  AttributionData,
  AuditRecord,
  BootstrapData,
  DisksData,
  DockerDfData,
  HistorySample,
  IncidentsStore,
  MonitorData,
  PushDevice,
  PushKeyData,
  ServiceMemoryPoint,
  ServicesData,
  SessionHistoryItem,
  SettingsData,
  SummaryData,
} from './types';

export type ThemeChoice = 'light' | 'dark' | 'warm' | 'system';

export interface NoticeState {
  tone: 'info' | 'ok' | 'warn' | 'crit';
  text: string;
}

export const bootstrapData = signal<BootstrapData | null>(null);
export const summaryData = signal<SummaryData | null>(null);
export const monitorData = signal<MonitorData | null>(null);
export const servicesData = signal<ServicesData | null>(null);
export const serviceMemoryData = signal<ServiceMemoryPoint[]>([]);
export const disksData = signal<DisksData | null>(null);
export const dockerDfData = signal<DockerDfData | null>(null);
export const incidentsData = signal<IncidentsStore | null>(null);
export const historyRange = signal<string>('3h');
export const historyData = signal<HistorySample[]>([]);
export const timelineIssue = signal('');
export const timelineIncidentsAvailable = signal(false);
export const timelineLoading = signal(false);
export const attributionData = signal<AttributionData | null>(null);
export const sessionHistoryData = signal<SessionHistoryItem[]>([]);
export const auditData = signal<AuditRecord[]>([]);
export const settingsData = signal<SettingsData | null>(null);
export const pushKeyData = signal<PushKeyData | null>(null);
export const pushDevicesData = signal<PushDevice[]>([]);

export const notice = signal<NoticeState | null>(null);
export const loadingState = signal<boolean>(false);
export const sseConnected = signal<boolean>(false);
export const themeChoice = signal<ThemeChoice>('system');

const THEME_STORAGE_KEY = 'wrg_theme_v4';

export function applyTheme(choice: ThemeChoice): void {
  themeChoice.value = choice;
  try {
    localStorage.setItem(THEME_STORAGE_KEY, choice);
  } catch {
    // Private browsing or disabled storage.
  }
  const prefersDark = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;
  const resolved = choice === 'system' ? (prefersDark ? 'dark' : 'light') : choice;
  document.documentElement.dataset.theme = resolved;
}

export function initTheme(): () => void {
  let saved: ThemeChoice = 'system';
  try {
    const raw = localStorage.getItem(THEME_STORAGE_KEY);
    if (raw === 'light' || raw === 'dark' || raw === 'warm' || raw === 'system') {
      saved = raw;
    }
  } catch {
    // Ignore.
  }
  applyTheme(saved);
  if (window.matchMedia) {
    const mql = window.matchMedia('(prefers-color-scheme: dark)');
    const onChange = () => {
      if (themeChoice.value === 'system') applyTheme('system');
    };
    mql.addEventListener('change', onChange);
    return () => mql.removeEventListener('change', onChange);
  }
  return () => {};
}

export function showNotice(text: string, tone: NoticeState['tone'] = 'info'): void {
  notice.value = { text, tone };
}

export function clearNotice(): void {
  notice.value = null;
}

function errorText(err: unknown): string {
  if (err instanceof ApiError) return err.message;
  if (err instanceof Error) return err.message;
  return '요청 중 오류가 발생했습니다.';
}

let inFlightRefresh = false;
let queuedForceRefresh = false;

export async function initBootstrap(): Promise<BootstrapData | null> {
  try {
    const data = await apiGet<BootstrapData>('/api/bootstrap');
    bootstrapData.value = data;
    setCsrfToken(data.csrf);
    return data;
  } catch (err) {
    showNotice(`인증 초기화 실패: ${errorText(err)}`, 'crit');
    return null;
  }
}

export async function refreshCore(force = false): Promise<void> {
  if (inFlightRefresh) {
    if (force) queuedForceRefresh = true;
    return;
  }
  inFlightRefresh = true;
  loadingState.value = true;
  const failures: string[] = [];
  try {
    const suffix = force ? '?force=1' : '';
    // Skip redundant /api/monitor polling on background ticks when SSE already streams live metrics.
    const skipMonitor = !force && sseConnected.value && monitorData.value !== null;
    const [mon, svc, dsk, inc] = await Promise.allSettled([
      skipMonitor ? Promise.resolve(monitorData.value as MonitorData) : apiGet<MonitorData>(`/api/monitor${suffix}`),
      apiGet<ServicesData>('/api/services'),
      apiGet<DisksData>(`/api/disks${suffix}`),
      apiGet<IncidentsStore>('/api/incidents'),
    ]);
    if (mon.status === 'fulfilled') monitorData.value = mon.value;
    else failures.push(`자원(${errorText(mon.reason)})`);

    if (svc.status === 'fulfilled') servicesData.value = svc.value;
    else failures.push(`서비스(${errorText(svc.reason)})`);

    if (dsk.status === 'fulfilled') disksData.value = dsk.value;
    else failures.push(`디스크(${errorText(dsk.reason)})`);

    if (inc.status === 'fulfilled') incidentsData.value = inc.value;
    else failures.push(`사건(${errorText(inc.reason)})`);

    if (failures.length === 4) {
      showNotice(`데이터를 불러오지 못했습니다: ${failures[0]}`, 'crit');
    } else if (failures.length > 0) {
      showNotice(`일부 갱신 실패: ${failures.join(', ')}`, 'warn');
    } else if (notice.value?.tone === 'warn' || notice.value?.tone === 'crit') {
      clearNotice();
    }
  } finally {
    inFlightRefresh = false;
    loadingState.value = false;
    if (queuedForceRefresh) {
      queuedForceRefresh = false;
      void refreshCore(true);
    }
  }
}

export async function loadServicesExtras(): Promise<void> {
  const res = await Promise.allSettled([
    apiGet<ServicesData>('/api/services'),
    apiGet<ServiceMemoryPoint[]>('/api/service-memory'),
  ]);
  if (res[0].status === 'fulfilled') servicesData.value = res[0].value;
  if (res[1].status === 'fulfilled') serviceMemoryData.value = res[1].value;
}

export async function loadStorageExtras(force = false): Promise<void> {
  const res = await Promise.allSettled([
    apiGet<DisksData>(`/api/disks${force ? '?force=1' : ''}`),
    apiGet<DockerDfData>('/api/docker-df'),
  ]);
  if (res[0].status === 'fulfilled') disksData.value = res[0].value;
  if (res[1].status === 'fulfilled') dockerDfData.value = res[1].value;
}

let timelineAbort: AbortController | null = null;
let timelineSeq = 0;

export async function loadTimelineData(range?: string): Promise<void> {
  const r = range || historyRange.value;
  if (r !== historyRange.value) {
    historyData.value = [];
    attributionData.value = null;
  }
  timelineLoading.value = true;
  historyRange.value = r;
  if (timelineAbort) {
    timelineAbort.abort();
  }
  const ctrl = new AbortController();
  timelineAbort = ctrl;
  const seq = ++timelineSeq;
  const [hist, attr, inc, aud] = await Promise.allSettled([
    apiGet<HistorySample[]>(`/api/history?range=${encodeURIComponent(r)}`, ctrl.signal),
    apiGet<AttributionData>(`/api/attribution?range=${encodeURIComponent(r)}`, ctrl.signal),
    apiGet<IncidentsStore>('/api/incidents', ctrl.signal),
    apiGet<AuditRecord[]>('/api/audit', ctrl.signal),
  ]);
  if (seq !== timelineSeq || ctrl.signal.aborted) return;
  timelineLoading.value = false;
  timelineIncidentsAvailable.value = inc.status === 'fulfilled' && !inc.value.stale;
  timelineIssue.value = hist.status === 'rejected' ? '이력 조회 실패 · 마지막으로 받은 자료만 표시합니다.'
    : attr.status === 'rejected' ? '프로젝트 이력 조회에 실패했습니다.'
    : inc.status === 'rejected' ? '사건 조회 실패 · 새 사건 집계를 표시할 수 없습니다.'
    : inc.value.stale ? '사건 기록의 갱신이 늦어 이전 사건만 표시합니다.' : '';
  if (hist.status === 'fulfilled') historyData.value = hist.value;
  if (attr.status === 'fulfilled') attributionData.value = attr.value;
  else attributionData.value = null;
  if (inc.status === 'fulfilled') incidentsData.value = inc.value;
  if (aud.status === 'fulfilled') auditData.value = aud.value;
}

export async function loadSessionHistory(): Promise<void> {
  try {
    sessionHistoryData.value = await apiGet<SessionHistoryItem[]>('/api/session-history');
  } catch {
    // Non-critical secondary view.
  }
}

export async function loadSettingsData(): Promise<void> {
  const [cfg, pkey, pdev] = await Promise.allSettled([
    apiGet<SettingsData>('/api/settings'),
    apiGet<PushKeyData>('/api/push/key'),
    apiGet<{ devices: PushDevice[] }>('/api/push/devices'),
  ]);
  if (cfg.status === 'fulfilled') settingsData.value = cfg.value;
  if (pkey.status === 'fulfilled') pushKeyData.value = pkey.value;
  if (pdev.status === 'fulfilled') pushDevicesData.value = pdev.value.devices || [];
}

let eventSource: EventSource | null = null;
let pollTimer: number | null = null;
let visibilityHandler: (() => void) | null = null;

function connectEventSource(): void {
  if (typeof EventSource === 'undefined' || eventSource || document.hidden) return;
  const es = new EventSource('/api/stream?metrics=1');
  eventSource = es;
  es.addEventListener('open', () => {
    sseConnected.value = true;
  });
  es.addEventListener('summary', (ev: MessageEvent) => {
    try {
      const parsed = JSON.parse(ev.data);
      if (parsed && !parsed.error) {
        summaryData.value = parsed as SummaryData;
        sseConnected.value = true;
      }
    } catch {
      // Ignore malformed frame.
    }
  });
  es.addEventListener('metrics', (ev: MessageEvent) => {
    try {
      const parsed = JSON.parse(ev.data);
      if (parsed && parsed.metrics) {
        monitorData.value = parsed as MonitorData;
        sseConnected.value = true;
      }
    } catch {
      // Ignore.
    }
  });
  es.addEventListener('error', () => {
    sseConnected.value = false;
  });
}

function disconnectEventSource(): void {
  if (eventSource) {
    eventSource.close();
    eventSource = null;
  }
  sseConnected.value = false;
}

export function startLiveUpdates(): () => void {
  stopLiveUpdates();
  const refreshSec = bootstrapData.value?.refresh_seconds ?? 30;
  connectEventSource();
  visibilityHandler = () => {
    if (document.hidden) {
      disconnectEventSource();
    } else {
      connectEventSource();
      void refreshCore(false);
    }
  };
  document.addEventListener('visibilitychange', visibilityHandler);
  if (refreshSec > 0) {
    pollTimer = window.setInterval(() => {
      if (!document.hidden) {
        void refreshCore(false);
      }
    }, refreshSec * 1000);
  }
  return stopLiveUpdates;
}

export function stopLiveUpdates(): void {
  disconnectEventSource();
  if (visibilityHandler) {
    document.removeEventListener('visibilitychange', visibilityHandler);
    visibilityHandler = null;
  }
  if (pollTimer !== null) {
    window.clearInterval(pollTimer);
    pollTimer = null;
  }
}
