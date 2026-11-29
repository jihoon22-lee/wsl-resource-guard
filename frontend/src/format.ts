export const KIB_PER_GIB = 1024 * 1024;
export const BYTES_PER_GIB = 1024 ** 3;

export function fmtGiBFromKiB(kib: number | null | undefined, digits = 2): string {
  if (kib == null || !Number.isFinite(kib)) return '—';
  const gib = kib / KIB_PER_GIB;
  if (gib < 0.1 && kib > 0) return `${(kib / 1024).toFixed(0)} MiB`;
  return `${gib.toFixed(digits)} GiB`;
}

export function fmtGiBFromBytes(bytes: number | null | undefined, digits = 1): string {
  if (bytes == null || !Number.isFinite(bytes)) return '—';
  const gib = bytes / BYTES_PER_GIB;
  if (gib >= 1024) return `${(gib / 1024).toFixed(2)} TiB`;
  if (gib < 0.1 && bytes > 0) return `${(bytes / (1024 ** 2)).toFixed(0)} MiB`;
  return `${gib.toFixed(digits)} GiB`;
}

export function fmtMiB(mib: number | null | undefined): string {
  if (mib == null || !Number.isFinite(mib)) return '—';
  if (mib >= 1024) return `${(mib / 1024).toFixed(1)} GiB`;
  return `${Math.round(mib)} MiB`;
}

export function fmtPercent(val: number | null | undefined, digits = 1): string {
  if (val == null || !Number.isFinite(val)) return '—';
  return `${val.toFixed(digits)}%`;
}

/** Monospace plain integer PID with NO locale thousands separators (fixes audit bug #8). */
export function fmtPid(pid: number | null | undefined): string {
  if (pid == null || !Number.isFinite(pid)) return '—';
  return String(Math.trunc(pid));
}

export function fmtDuration(seconds: number | null | undefined): string {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return '—';
  const s = Math.floor(seconds);
  if (s < 60) return `${s}초`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}분`;
  const h = Math.floor(m / 60);
  const rm = m % 60;
  if (h < 24) return rm ? `${h}시간 ${rm}분` : `${h}시간`;
  const d = Math.floor(h / 24);
  const rh = h % 24;
  return rh ? `${d}일 ${rh}시간` : `${d}일`;
}

export function fmtRelative(epochSeconds: number | null | undefined): string {
  if (!epochSeconds || !Number.isFinite(epochSeconds)) return '미확인';
  const diff = Math.floor(Date.now() / 1000 - epochSeconds);
  if (diff < 0) return '방금';
  if (diff < 10) return '방금 전';
  if (diff < 60) return `${diff}초 전`;
  if (diff < 3600) return `${Math.floor(diff / 60)}분 전`;
  if (diff < 86400) return `${Math.floor(diff / 3600)}시간 전`;
  return `${Math.floor(diff / 86400)}일 전`;
}

export function fmtTime(epochSeconds: number | null | undefined, withDate = false): string {
  if (!epochSeconds || !Number.isFinite(epochSeconds)) return '—';
  const d = new Date(epochSeconds * 1000);
  const pad = (n: number) => String(n).padStart(2, '0');
  const t = `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  if (!withDate) return t;
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export function fmtAxisTime(epochSeconds: number, spanSeconds: number): string {
  const d = new Date(epochSeconds * 1000);
  const pad = (n: number) => String(n).padStart(2, '0');
  if (spanSeconds >= 48 * 3600) {
    return `${pad(d.getMonth() + 1)}/${pad(d.getDate())} ${pad(d.getHours())}:00`;
  }
  return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export function severityLabel(sev: string | undefined): string {
  switch (sev) {
    case 'normal': return '정상';
    case 'warning': return '주의';
    case 'critical': return '위험';
    default: return '미확인';
  }
}

/** Complete Korean state mapping including dead & reloading (fixes audit bug #5). */
export function serviceStateInfo(state: string): { label: string; tone: 'ok' | 'warn' | 'crit' | 'muted' } {
  switch (state) {
    case 'active': return { label: '실행 중', tone: 'ok' };
    case 'inactive':
    case 'dead': return { label: '중지됨', tone: 'muted' };
    case 'failed': return { label: '실패', tone: 'crit' };
    case 'degraded': return { label: '일부 중지', tone: 'warn' };
    case 'activating': return { label: '시작 중', tone: 'warn' };
    case 'deactivating': return { label: '중지 중', tone: 'warn' };
    case 'reloading': return { label: '재적용 중', tone: 'warn' };
    case 'missing': return { label: '컨테이너 없음', tone: 'warn' };
    default: return { label: '미확인', tone: 'muted' };
  }
}

export function channelStatusLabel(status: string): { label: string; tone: 'ok' | 'warn' | 'muted' } {
  switch (status) {
    case 'enabled':
    case 'configured': return { label: '활성', tone: 'ok' };
    case 'disabled': return { label: '비활성', tone: 'muted' };
    case 'not configured': return { label: '미설정', tone: 'warn' };
    default: return { label: status, tone: 'muted' };
  }
}
