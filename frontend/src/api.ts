let csrfToken = '';

export function setCsrfToken(token: string): void {
  csrfToken = token;
}

export function getCsrfToken(): string {
  return csrfToken;
}

export class ApiError extends Error {
  status: number;
  code: string;

  constructor(message: string, status: number, code = '') {
    super(message);
    this.status = status;
    this.code = code;
  }
}

async function parseResponse<T>(res: Response): Promise<T> {
  const ct = res.headers.get('content-type') || '';
  if (ct.includes('application/json')) {
    const data = await res.json();
    if (!res.ok) {
      const msg = (data && typeof data.error === 'string' && data.error) || `HTTP ${res.status}`;
      const code = (data && typeof data.code === 'string' && data.code) || '';
      throw new ApiError(msg, res.status, code);
    }
    return data as T;
  }
  const text = await res.text();
  if (!res.ok) {
    throw new ApiError(`HTTP ${res.status}${text ? ` · ${text.slice(0, 120)}` : ''}`, res.status);
  }
  return text as unknown as T;
}

export async function apiGet<T>(path: string, signal?: AbortSignal): Promise<T> {
  const res = await fetch(path, {
    method: 'GET',
    credentials: 'same-origin',
    headers: { Accept: 'application/json' },
    signal,
  });
  return parseResponse<T>(res);
}

async function refreshCsrfToken(): Promise<boolean> {
  try {
    const res = await fetch('/api/bootstrap', {
      method: 'GET',
      credentials: 'same-origin',
      headers: { Accept: 'application/json' },
    });
    if (!res.ok) return false;
    const data = await res.json();
    if (data && typeof data.csrf === 'string' && data.csrf) {
      csrfToken = data.csrf;
      return true;
    }
  } catch {
    // Fall through to original error.
  }
  return false;
}

export async function apiPost<T>(path: string, body: unknown = {}, retried = false): Promise<T> {
  const res = await fetch(path, {
    method: 'POST',
    credentials: 'same-origin',
    headers: {
      'Content-Type': 'application/json',
      Accept: 'application/json',
      'X-CSRF-Token': csrfToken,
    },
    body: JSON.stringify(body),
  });
  if (res.status === 403 && !retried) {
    const refreshed = await refreshCsrfToken();
    if (refreshed) {
      return apiPost<T>(path, body, true);
    }
  }
  return parseResponse<T>(res);
}
