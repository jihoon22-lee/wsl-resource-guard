import type { ComponentChildren } from 'preact';
import { currentRoute, navigate, type PrimaryRoute } from '../router';
import {
  applyTheme,
  clearNotice,
  incidentsData,
  loadingState,
  monitorData,
  notice,
  refreshCore,
  servicesData,
  sseConnected,
  summaryData,
  themeChoice,
  type ThemeChoice,
} from '../store';
import { severityLabel } from '../format';

interface NavTab {
  id: PrimaryRoute;
  label: string;
  shortLabel: string;
  icon: string;
}

const NAV_TABS: NavTab[] = [
  { id: 'overview', label: '개요', shortLabel: '개요', icon: '◉' },
  { id: 'workloads', label: '워크로드', shortLabel: '워크로드', icon: '⚡' },
  { id: 'services', label: '서비스', shortLabel: '서비스', icon: '▣' },
  { id: 'storage', label: '스토리지', shortLabel: '디스크', icon: '◫' },
  { id: 'timeline', label: '타임라인', shortLabel: '타임라인', icon: '◷' },
  { id: 'settings', label: '설정', shortLabel: '설정', icon: '⚙' },
];

const THEME_CYCLE: ThemeChoice[] = ['light', 'dark', 'warm', 'system'];
const THEME_ICON: Record<ThemeChoice, string> = {
  light: '☀',
  dark: '☾',
  warm: '◐',
  system: 'A',
};
const THEME_LABEL: Record<ThemeChoice, string> = {
  light: '라이트',
  dark: '다크',
  warm: '웜',
  system: '자동',
};

export function Layout({ children }: { children: ComponentChildren }) {
  const route = currentRoute.value;
  const activeTab: PrimaryRoute =
    route.name === 'incident'
      ? 'timeline'
      : route.name === 'target' || route.name === 'action'
        ? 'workloads'
        : route.name;

  const sev = summaryData.value?.severity || monitorData.value?.severity || 'unknown';
  const activeIncidentCount = (incidentsData.value?.incidents || []).filter((i) => i.state !== 'resolved').length;
  const serviceProblems =
    summaryData.value?.service_problems ??
    (servicesData.value?.services || []).filter(
      (s) =>
        s.category === 'app' &&
        (s.state === 'failed' ||
          s.state === 'degraded' ||
          s.state === 'missing' ||
          s.state === 'unknown' ||
          Boolean(s.error) ||
          Boolean(s.drift) ||
          (s.autostart && s.state !== 'active') ||
          (s.state === 'active' && s.health && s.health.ok !== true))
    ).length;

  const nextTheme = () => {
    const idx = THEME_CYCLE.indexOf(themeChoice.value);
    applyTheme(THEME_CYCLE[(idx + 1) % THEME_CYCLE.length]);
  };

  return (
    <div class="app-shell">
      <header class="topbar">
        <div class="topbar-inner">
          <a
            class="brand"
            href="#overview"
            onClick={(e) => {
              e.preventDefault();
              navigate('overview');
            }}
          >
            <span class={`brand-dot sev-${sev}`} aria-hidden="true" />
            <span class="brand-name">Resource Guard</span>
            <span class={`brand-sev pill pill-${sev === 'normal' ? 'ok' : sev === 'warning' ? 'warn' : sev === 'critical' ? 'crit' : 'muted'}`}>
              {severityLabel(sev)}
            </span>
          </a>

          <nav class="nav-desktop" aria-label="주요 메뉴">
            {NAV_TABS.map((tab) => {
              const badgeCount =
                tab.id === 'timeline'
                  ? activeIncidentCount
                  : tab.id === 'services'
                    ? serviceProblems
                    : 0;
              return (
                <a
                  key={tab.id}
                  href={`#${tab.id}`}
                  class={`nav-link${activeTab === tab.id ? ' is-active' : ''}`}
                  aria-current={activeTab === tab.id ? 'page' : undefined}
                  onClick={(e) => {
                    e.preventDefault();
                    navigate(tab.id);
                  }}
                >
                  <span>{tab.label}</span>
                  {badgeCount > 0 && <span class="nav-badge">{badgeCount}</span>}
                </a>
              );
            })}
          </nav>

          <div class="topbar-actions">
            <span
              class={`live-chip${sseConnected.value ? ' is-live' : ''}`}
              title={sseConnected.value ? '실시간 스트림 연결됨' : '주기적 폴링 모드'}
            >
              <span class="live-dot" />
              <span class="live-label">{sseConnected.value ? 'LIVE' : 'POLL'}</span>
            </span>
            <button
              type="button"
              id="refresh"
              class="btn btn-ghost btn-sm"
              disabled={loadingState.value}
              onClick={() => void refreshCore(true)}
              title="지금 새로고침"
            >
              {loadingState.value ? '갱신 중…' : '새로고침'}
            </button>
            <button
              type="button"
              id="theme-toggle"
              class="btn btn-ghost btn-sm"
              onClick={nextTheme}
              title={`테마 전환 (현재: ${THEME_LABEL[themeChoice.value]})`}
            >
              {THEME_ICON[themeChoice.value]} <span class="hide-xs">{THEME_LABEL[themeChoice.value]}</span>
            </button>
          </div>
        </div>
      </header>

      {notice.value && (
        <div id="notice" class={`notice-bar notice-${notice.value.tone}`} role="status" aria-live="polite">
          <span>{notice.value.text}</span>
          <button type="button" class="btn btn-ghost btn-sm" onClick={clearNotice} aria-label="알림 닫기">
            닫기
          </button>
        </div>
      )}

      <main class="main-container">{children}</main>

      <nav class="nav-mobile" aria-label="모바일 메뉴">
        {NAV_TABS.map((tab) => {
          const badgeCount =
            tab.id === 'timeline'
              ? activeIncidentCount
              : tab.id === 'services'
                ? serviceProblems
                : 0;
          return (
            <a
              key={tab.id}
              href={`#${tab.id}`}
              class={`nav-mobile-item${activeTab === tab.id ? ' is-active' : ''}`}
              aria-current={activeTab === tab.id ? 'page' : undefined}
              onClick={(e) => {
                e.preventDefault();
                navigate(tab.id);
              }}
            >
              <span class="nav-mobile-icon" aria-hidden="true">
                {tab.icon}
                {badgeCount > 0 && <span class="nav-mobile-badge">{badgeCount}</span>}
              </span>
              <span class="nav-mobile-label">{tab.shortLabel}</span>
            </a>
          );
        })}
      </nav>
    </div>
  );
}
