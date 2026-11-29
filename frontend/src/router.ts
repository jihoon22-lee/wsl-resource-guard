import { signal } from '@preact/signals';

export type PrimaryRoute = 'overview' | 'workloads' | 'services' | 'storage' | 'timeline' | 'settings';
export type SubRoute = 'incident' | 'target' | 'action';
export type RouteName = PrimaryRoute | SubRoute;

export interface ParsedRoute {
  name: RouteName;
  params: Record<string, string>;
}

const LEGACY_REDIRECTS: Record<string, { name: PrimaryRoute; tab?: string }> = {
  top: { name: 'workloads', tab: 'projects' },
  sessions: { name: 'workloads', tab: 'sessions' },
  mcp: { name: 'workloads', tab: 'mcp' },
  disks: { name: 'storage' },
  history: { name: 'timeline', tab: 'charts' },
  alerts: { name: 'timeline', tab: 'incidents' },
  audit: { name: 'timeline', tab: 'audit' },
};

const VALID_ROUTES = new Set<RouteName>([
  'overview', 'workloads', 'services', 'storage', 'timeline', 'settings',
  'incident', 'target', 'action',
]);

export function parseHash(rawHash: string): { route: ParsedRoute; redirectedHash?: string } {
  const cleaned = rawHash.replace(/^#\/?/, '').trim();
  if (!cleaned) {
    return { route: { name: 'overview', params: {} } };
  }
  const [rawName, query = ''] = cleaned.split('?', 2);
  const params: Record<string, string> = {};
  if (query) {
    for (const [k, v] of new URLSearchParams(query).entries()) {
      params[k] = v;
    }
  }
  const lower = rawName.toLowerCase();
  if (lower in LEGACY_REDIRECTS) {
    const redir = LEGACY_REDIRECTS[lower];
    if (redir.tab && !params.tab) params.tab = redir.tab;
    const qs = new URLSearchParams(params).toString();
    const redirectedHash = `#${redir.name}${qs ? '?' + qs : ''}`;
    return { route: { name: redir.name, params }, redirectedHash };
  }
  if (VALID_ROUTES.has(lower as RouteName)) {
    return { route: { name: lower as RouteName, params } };
  }
  return { route: { name: 'overview', params: {} }, redirectedHash: '#overview' };
}

export const currentRoute = signal<ParsedRoute>(parseHash(window.location.hash).route);

export function navigate(name: RouteName, params?: Record<string, string>): void {
  const qs = params && Object.keys(params).length ? '?' + new URLSearchParams(params).toString() : '';
  const target = `#${name}${qs}`;
  if (window.location.hash !== target) {
    window.location.hash = target;
  } else {
    currentRoute.value = { name, params: params || {} };
  }
}

export function initRouter(): () => void {
  const sync = () => {
    const { route, redirectedHash } = parseHash(window.location.hash);
    if (redirectedHash && window.location.hash !== redirectedHash) {
      window.history.replaceState(null, '', redirectedHash);
    }
    currentRoute.value = route;
  };
  sync();
  window.addEventListener('hashchange', sync);
  return () => window.removeEventListener('hashchange', sync);
}
