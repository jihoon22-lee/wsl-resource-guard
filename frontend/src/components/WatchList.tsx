import { signal } from '@preact/signals';
import { useRef, useState } from 'preact/hooks';
import { fmtGiBFromBytes, fmtGiBFromKiB, fmtPercent, serviceStateInfo } from '../format';
import { monitorData, servicesData, showNotice } from '../store';

type Watch = { kind: 'session' | 'project' | 'service'; id: string; label: string };
const STORAGE = 'wrg_watches_v1';

function load(): Watch[] {
  try {
    const data = JSON.parse(localStorage.getItem(STORAGE) || '[]');
    if (Array.isArray(data)) return data.filter((w) => w && ['session', 'project', 'service'].includes(w.kind)
      && typeof w.id === 'string' && typeof w.label === 'string').slice(0, 32);
  } catch { /* Local preferences are optional. */ }
  return [];
}

const watches = signal<Watch[]>(load());

export function WatchButton({ kind, id, label }: Watch) {
  const same = (item: Watch) => item.kind === kind && item.id === id;
  const pinned = watches.value.some(same);
  const action = pinned ? '고정 해제' : '관심 대상 고정';
  const toggle = () => {
    if (!pinned && watches.value.length >= 32) {
      showNotice('관심 대상은 32개까지 고정할 수 있습니다.', 'warn');
      return;
    }
    watches.value = pinned ? watches.value.filter((w) => !same(w)) : [...watches.value, { kind, id, label }];
    try {
      localStorage.setItem(STORAGE, JSON.stringify(watches.value));
    } catch {
      showNotice('브라우저 저장소를 사용할 수 없어 현재 창에만 반영했습니다.', 'info');
    }
  };
  return (
    <button type="button" class="watch-toggle" aria-label={label + ' ' + action} aria-pressed={pinned}
      title={action} onClick={toggle}>{pinned ? '★' : '☆'}</button>
  );
}

export function WatchList() {
  const mon = monitorData.value;
  const services = servicesData.value?.services;
  if (!watches.value.length || !mon) return null;
  return (
    <section id="watch-list" class="card">
      <div class="card-head"><h2>관심 대상</h2><span class="small muted">이 브라우저에 저장됨</span></div>
      <div class="watch-grid">
        {watches.value.map((watch) => {
          let value = '현재 미관측';
          let note = '';
          let label = watch.label;
          if (watch.kind === 'session') {
            const s = mon.sessions.find((r) => r.identity?.id === watch.id);
            if (s) {
              value = fmtGiBFromKiB(s.rss_kib);
              note = 'CPU ' + fmtPercent(s.cpu_percent) + ' · MCP ' + s.mcp_count;
            }
          } else if (watch.kind === 'project') {
            const rows = mon.top.filter((p) => p.project === watch.id);
            if (rows.length) {
              value = fmtGiBFromKiB(rows.reduce((sum, p) => sum + p.rss_kib, 0));
              note = rows.length + '개 세션';
            }
          } else {
            const svc = services?.find((r) => r.id === watch.id);
            if (svc) {
              value = fmtGiBFromBytes(svc.memory_bytes, 2);
              note = serviceStateInfo(svc.state).label;
              label = svc.name;
            }
          }
          return <article key={watch.kind + watch.id}>
            <div><WatchButton {...watch} /><strong>{label}</strong></div>
            <span class="small muted">{{ session: '세션', project: '프로젝트', service: '서비스' }[watch.kind]}</span>
            <strong class="mono">{value}</strong>
            <span class="small muted">{note}</span>
          </article>;
        })}
      </div>
    </section>
  );
}

// Freeze only the ordering. Each render takes all values and actions from the
// current snapshot, including when an old PID disappears or gets reused.
export function useRowOrder(locked = false) {
  const last = useRef<string[]>([]);
  const [order, setOrder] = useState<string[] | null>(null);
  const [focus, setFocus] = useState<string[] | null>(null);
  function arrange<T>(rows: T[], key: (row: T) => string) {
    const ids = rows.map(key);
    const rank = new Map((locked ? last.current : focus ?? order ?? []).map((id, i) => [id, i]));
    const sorted = rank.size ? [...rows].sort((a, b) =>
      (rank.get(key(a)) ?? Infinity) - (rank.get(key(b)) ?? Infinity)) : rows;
    if (!locked) last.current = sorted.map(key);
    const events = {
      onPointerEnter: (e: PointerEvent) => { if (e.pointerType !== 'touch') setOrder(ids); },
      onPointerLeave: () => setOrder(null),
      onFocusIn: (e: FocusEvent) => {
        if ((e.target as Element)?.matches(':focus-visible')) setFocus(sorted.map(key));
      },
      onFocusOut: (e: FocusEvent) => {
        if (!(e.currentTarget as Element).contains(e.relatedTarget as Node | null)) setFocus(null);
      },
    };
    return { sorted, events };
  }
  return { arrange, resetOrder: () => { setOrder(null); setFocus(null); } };
}
