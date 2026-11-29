"""Cohesive helpers for the root service controller.

Separates pure validation, HTTP health probing, log helpers, and push device
sanitization from the Controller orchestration class.
"""
from __future__ import annotations

import hashlib
import http.client
from pathlib import Path
import re
import time
from urllib.parse import urlsplit
import urllib.error
import urllib.request

from . import atomic

# A registered URL counts as up for any HTTP answer below 500: login pages and
# 401/403 still prove the app is serving. Timeouts and 5xx count as down.
HEALTH_TIMEOUT_SECONDS = 4
HEALTH_STALE_SECONDS = 180

LOG_SINCE_RE = re.compile(
    r'^(?:[0-9]{1,12}(?:\.[0-9]{1,6})?|[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|[+-][0-9]{2}:?[0-9]{2})?)$'
)
PUSH_DEVICE_ID_RE = re.compile(r'^[0-9a-f]{16}$')


def memory_limit(raw: str) -> int | None:
    """systemd MemoryHigh/MemoryMax in bytes; 'infinity' or junk means no limit."""
    return int(raw) if raw.isdigit() and int(raw) < 2**63 else None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect answer already proves the app serves; never follow it to another host."""

    def redirect_request(self, *args, **kwargs):
        return None


_probe_opener = urllib.request.build_opener(NoRedirect).open


def probe_url(url: str, opener=_probe_opener) -> dict:
    started = time.monotonic()
    result = {'checked_at': time.time()}
    try:
        with opener(urllib.request.Request(url, method='GET',
                                           headers={'User-Agent': 'wrg-health/1'}),
                    timeout=HEALTH_TIMEOUT_SECONDS) as response:
            status = response.status
    except urllib.error.HTTPError as exc:
        status = exc.code
        exc.close()  # An HTTP error still carries an open response body.
    except http.client.HTTPException as exc:
        result.update(ok=False, status=None, error=f'HTTP 응답 형식 오류 ({type(exc).__name__})')
        return result
    except (urllib.error.URLError, OSError, ValueError) as exc:
        reason = getattr(exc, 'reason', exc)
        result.update(ok=False, status=None, error=f'{type(reason).__name__}: {reason}'[:200])
        return result
    result.update(ok=status < 500, status=status,
                  latency_ms=round((time.monotonic() - started) * 1000))
    if status >= 500:
        result['error'] = f'HTTP {status}'
    return result


def container_runtime(containers: list[dict]) -> tuple:
    return tuple(sorted((c['id'], c['state'].get('StartedAt', '')) for c in containers))


def http_health(health: dict, runtime) -> dict:
    result = {k: v for k, v in health.items() if k not in ('url', '_runtime')}
    if health.get('_runtime') != runtime:
        return {'ok': None, 'status': None, 'checked_at': None,
                'error': '서비스 실행이 변경돼 HTTP 응답을 다시 확인 중입니다.'}
    checked = health.get('checked_at')
    if (type(checked) not in (int, float)
            or not 0 <= time.time() - checked <= HEALTH_STALE_SECONDS):
        result.update(ok=None, status=None, stale=True,
                      error='최근 HTTP 검사 결과를 확인할 수 없습니다.')
    return result


def service_url(origin: str, port: int | None) -> str:
    """Dashboard URL for a known app port, derived from the site origin."""
    if not port:
        return ''
    try:
        parsed = urlsplit(origin)
        host = parsed.hostname
    except ValueError:
        return ''
    if not host:
        return ''
    if ':' in host:  # IPv6 literal
        host = f'[{host}]'
    return f'{parsed.scheme or "https"}://{host}:{port}'


def unit_detail(state: dict) -> str:
    # An active oneshot's launcher exited; that does not mean its app stopped.
    if (state.get('ActiveState') == 'active' and state.get('SubState') == 'exited'
            and state.get('Type') == 'oneshot' and state.get('RemainAfterExit') == 'yes'):
        return '시작 완료 · 활성 상태 유지'
    return state.get('SubState', '')


def validate_service_name(name: object) -> str:
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80 or any(ord(ch) < 32 for ch in name):
        raise ValueError('표시 이름은 1~80자여야 합니다.')
    return name.strip()


def validate_service_url(url: object) -> str:
    if not isinstance(url, str) or len(url) > 2048 or any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise ValueError('접속 URL이 올바르지 않습니다.')
    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise ValueError('접속 URL이 올바르지 않습니다.') from exc
    if url and (parsed.scheme not in ('https', 'http') or not parsed.hostname
                or parsed.username or parsed.password):
        raise ValueError('접속 URL은 인증정보 없는 HTTP(S) 주소여야 합니다.')
    try:
        parsed.port
    except ValueError as exc:
        raise ValueError('접속 URL 포트가 올바르지 않습니다.') from exc
    return url


def validate_log_since(since: object) -> str | None:
    if since is None or since == '':
        return None
    if not isinstance(since, str) or len(since) > 64 or not LOG_SINCE_RE.fullmatch(since.strip()):
        raise ValueError('로그 시작 시각(since) 형식이 올바르지 않습니다.')
    return since.strip()


def push_device_id(endpoint: str) -> str:
    return hashlib.sha256(endpoint.encode('utf-8')).hexdigest()[:16]


def sanitize_push_devices(subscriptions: list[dict]) -> list[dict]:
    """Return safe device metadata without exposing raw endpoints or crypto keys."""
    devices = []
    for sub in subscriptions:
        endpoint = sub.get('endpoint')
        if not isinstance(endpoint, str) or not endpoint:
            continue
        try:
            host = (urlsplit(endpoint).hostname or '').lower()
        except ValueError:
            host = ''
        devices.append({
            'id': push_device_id(endpoint),
            'label': str(sub.get('label', '') or '')[:80],
            'created_at': sub.get('created_at', 0),
            'host': host,
        })
    return devices


def atomic_json(path: Path, value: object, mode: int = 0o600) -> None:
    atomic.write_json(path, value, mode=mode, indent=2, trailing_newline=True)


def tail_lines(path: Path, count: int, max_bytes: int = 4 * 1024 * 1024) -> list[str]:
    try:
        with path.open('rb') as handle:
            handle.seek(0, 2)
            size = handle.tell()
            offset = max(0, size - max_bytes)
            handle.seek(offset)
            data = handle.read(max_bytes)
        lines = data.decode('utf-8', errors='replace').splitlines()
        if offset and lines:
            lines.pop(0)
        return lines[-count:]
    except FileNotFoundError:
        return []


def rotate_lines(path: Path, max_bytes: int, keep_lines: int) -> None:
    try:
        if path.stat().st_size <= max_bytes:
            return
    except OSError:
        return
    atomic.write_text(path, '\n'.join(tail_lines(path, keep_lines)) + '\n')
