"""Private Tailscale ASGI dashboard (Starlette); service execution is delegated over a Unix socket."""
from __future__ import annotations

import asyncio
import base64
from collections import deque
from datetime import datetime, timezone
import hashlib
import hmac
import html
import inspect
import json
import mimetypes
from pathlib import Path
import re
import secrets
import time
from urllib.parse import urlsplit

from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from .services import (
    ERROR_STATUSES,
    ServiceError,
    ServiceUnavailable,
    async_request_control,
)

# Strict policy: no inline styles or scripts; markup must not emit style=
# attributes. JS el.style.* property assignment is not governed by CSP.
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; "
    "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
    "base-uri 'none'; form-action 'self'"
)

WEB_DIR = Path(__file__).resolve().parent / 'web'
DIST_DIR = WEB_DIR / 'dist'

SESSION_COOKIE_NAME = 'wrg_session'
SESSION_LIFETIME_SECONDS = 3600
MAX_CONTENT_LENGTH = 16384
STREAM_POLL_SECONDS = 3.0
LOG_STREAM_POLL_SECONDS = 2.0


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def _b64url_decode(text: str) -> bytes:
    padding = '=' * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def _sign_session(secret_key: bytes, payload: dict) -> str:
    body = _b64url_encode(json.dumps(payload, separators=(',', ':')).encode('utf-8'))
    sig = _b64url_encode(hmac.new(secret_key, body.encode('ascii'), hashlib.sha256).digest())
    return f'{body}.{sig}'


def _load_session(secret_key: bytes, cookie: str | None) -> dict:
    if not cookie or '.' not in cookie or len(cookie) > 2048:
        return {}
    body, sig = cookie.split('.', 1)
    expected = _b64url_encode(hmac.new(secret_key, body.encode('ascii'), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expected):
        return {}
    try:
        data = json.loads(_b64url_decode(body).decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    exp = data.get('exp')
    if type(exp) not in (int, float) or exp <= time.time():
        return {}
    return data


def _is_unix_transport(scope: dict) -> bool:
    """True only when arriving over our dedicated Unix Domain Socket listener."""
    if scope.get('wrg.transport') == 'unix':
        return True
    server = scope.get('server')
    client = scope.get('client')
    if (isinstance(server, (tuple, list)) and len(server) == 2
            and isinstance(server[0], str) and server[0].startswith('/') and server[1] is None
            and (client is None or (isinstance(client, (tuple, list)) and len(client) >= 1 and not client[0]))):
        return True
    return False


def _security_headers(response: Response) -> Response:
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['Referrer-Policy'] = 'no-referrer'
    response.headers['Content-Security-Policy'] = CSP
    return response


def _render_access_html(message: str, origin: str) -> str:
    template_path = WEB_DIR / 'access.html'
    try:
        template = template_path.read_text(encoding='utf-8')
    except OSError:
        template = '<!doctype html><html lang="ko"><body><h1>본인 PC 관리 화면</h1><p>{{ message }}</p></body></html>'
    return (
        template
        .replace('{{ message }}', html.escape(str(message)))
        .replace('{{ origin }}', html.escape(str(origin), quote=True))
    )


_HASHED_ASSET_RE = re.compile(r'^[A-Za-z0-9_.-]+-[A-Za-z0-9_-]{6,}\.(?:js|css)$')


def _is_hashed_dist_asset(target: Path) -> bool:
    try:
        return target.resolve().is_relative_to(DIST_DIR.resolve()) and _HASHED_ASSET_RE.fullmatch(target.name) is not None
    except OSError:
        return False


def _resolve_asset(rel_path: str) -> Path | None:
    if not rel_path or rel_path.startswith('/') or '..' in Path(rel_path).parts:
        return None
    if rel_path.endswith('.html'):
        return None
    candidates = [
        (DIST_DIR / 'assets', DIST_DIR / 'assets' / rel_path),
        (DIST_DIR, DIST_DIR / rel_path),
        (WEB_DIR, WEB_DIR / rel_path),
    ]
    for base, target in candidates:
        try:
            resolved_base = base.resolve()
            resolved_target = target.resolve()
        except OSError:
            continue
        if resolved_target.is_relative_to(resolved_base) and resolved_target.is_file():
            return resolved_target
    return None


def create_health_app() -> Starlette:
    """Dedicated minimal loopback-only app for /healthz; all other paths are 403."""
    async def healthz(request: Request) -> Response:
        client = request.client.host if request.client else ''
        if client not in ('127.0.0.1', '::1'):
            return _security_headers(JSONResponse({'error': 'Forbidden'}, status_code=403))
        return _security_headers(JSONResponse({'ok': True}))

    async def deny(request: Request) -> Response:
        return _security_headers(JSONResponse({'error': 'Direct TCP access is not allowed.'}, status_code=403))

    return Starlette(routes=[
        Route('/healthz', healthz, methods=['GET', 'HEAD']),
        Route('/{path:path}', deny, methods=['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS']),
    ])


def create_app(
    config: dict | None = None,
    control=None,
    sleep=None,
    stream_seconds: float | None = None,
) -> Starlette:
    settings = config if config is not None else json.loads(Path('/etc/wsl-resource-guard/web.json').read_text())
    origin = settings['origin'].rstrip('/')
    allowed_host = urlsplit(origin).netloc.lower()
    secret_key = str(settings['secret_key']).encode('utf-8')
    allowed_logins = set(settings['allowed_logins'])
    control_fn = async_request_control if control is None else control
    control_is_async = inspect.iscoroutinefunction(control_fn)

    async def call_control(payload: dict):
        if control_is_async:
            return await control_fn(payload)
        return control_fn(payload)

    async def do_sleep(seconds: float) -> None:
        if sleep is None:
            await asyncio.sleep(seconds)
            return
        res = sleep(seconds)
        if inspect.isawaitable(res):
            await res

    async def read_json_body(request: Request) -> object:
        raw_len = request.headers.get('content-length')
        if raw_len is not None:
            try:
                if int(raw_len) > MAX_CONTENT_LENGTH:
                    raise HTTPException(status_code=413, detail='요청 크기가 제한을 초과했습니다.')
            except ValueError:
                raise HTTPException(status_code=400, detail='Content-Length가 올바르지 않습니다.') from None
        chunks = []
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > MAX_CONTENT_LENGTH:
                raise HTTPException(status_code=413, detail='요청 크기가 제한을 초과했습니다.')
            chunks.append(chunk)
        raw = b''.join(chunks)
        if not raw:
            return None
        try:
            return json.loads(raw.decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            raise HTTPException(status_code=400, detail='JSON 요청 형식이 올바르지 않습니다.') from None

    def _error_response(request: Request, status_code: int, message: str, code: str = '') -> Response:
        if request.url.path.startswith('/api/'):
            body: dict[str, object] = {'error': message}
            if code:
                body['code'] = code
            return _security_headers(JSONResponse(body, status_code=status_code))
        return _security_headers(HTMLResponse(_render_access_html(message, origin), status_code=status_code))

    # --- Route handlers ---

    async def health(request: Request) -> Response:
        return JSONResponse({'ok': True})

    async def index(request: Request) -> Response:
        target = DIST_DIR / 'index.html'
        if not target.is_file():
            target = WEB_DIR / 'index.html'
        if target.is_file():
            return HTMLResponse(target.read_text(encoding='utf-8'))
        return HTMLResponse(
            '<!doctype html><html lang="ko"><head><meta charset="utf-8"><title>WSL Resource Guard</title></head>'
            '<body><main><h1>WSL Resource Guard</h1><p>프론트엔드 빌드가 없습니다. frontend/에서 pnpm build를 실행하세요.</p></main></body></html>'
        )

    async def service_worker(request: Request) -> Response:
        target = DIST_DIR / 'sw.js'
        if not target.is_file():
            target = WEB_DIR / 'sw.js'
        return Response(target.read_bytes(), media_type='text/javascript; charset=utf-8')

    async def static_asset(request: Request) -> Response:
        rel_path = request.path_params['path']
        target = _resolve_asset(rel_path)
        if target is None:
            raise HTTPException(status_code=404, detail='리소스를 찾을 수 없습니다.')
        media_type, _ = mimetypes.guess_type(str(target))
        if target.suffix == '.webmanifest':
            media_type = 'application/manifest+json'
        headers = {'Cache-Control': 'private, max-age=31536000, immutable'} if _is_hashed_dist_asset(target) else None
        return FileResponse(target, media_type=media_type, headers=headers)

    async def bootstrap(request: Request) -> Response:
        sess = request.state.session
        return JSONResponse({
            'csrf': sess['csrf'],
            'login': sess['login'],
            'origin': origin,
            'refresh_seconds': 30,
        })

    async def service_list(request: Request) -> Response:
        return JSONResponse(await call_control({'op': 'list'}))

    async def discover(request: Request) -> Response:
        return JSONResponse(await call_control({'op': 'discover'}))

    async def monitor(request: Request) -> Response:
        return JSONResponse(await call_control({'op': 'monitor', 'force': request.query_params.get('force') == '1'}))

    async def history(request: Request) -> Response:
        return JSONResponse(await call_control({'op': 'history', 'range': request.query_params.get('range', '3h')}))

    async def attribution(request: Request) -> Response:
        return JSONResponse(await call_control({'op': 'attribution', 'range': request.query_params.get('range', '3h')}))

    async def session_history(request: Request) -> Response:
        return JSONResponse(await call_control({'op': 'session-history'}))

    async def alerts(request: Request) -> Response:
        return JSONResponse(await call_control({'op': 'alerts'}))

    async def incidents(request: Request) -> Response:
        return JSONResponse(await call_control({'op': 'incidents', 'id': request.query_params.get('id')}))

    async def target_detail(request: Request) -> Response:
        return JSONResponse(await call_control({'op': 'target-detail', 'id': request.path_params['identifier']}))

    async def incident_decision(request: Request) -> Response:
        body = await read_json_body(request)
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail='요청 형식이 올바르지 않습니다.')
        return JSONResponse(await call_control({
            'op': 'incident-decision',
            'id': request.path_params['identifier'],
            'choice': body.get('choice'),
            'minutes': body.get('minutes'),
            'actor': request.state.session['login'],
        }))

    async def action_preview(request: Request) -> Response:
        body = await read_json_body(request)
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail='요청 형식이 올바르지 않습니다.')
        return JSONResponse(await call_control({
            'op': 'action-preview',
            'id': body.get('target_id'),
            'actor': request.state.session['login'],
        }))

    async def action_execute(request: Request) -> Response:
        body = await read_json_body(request)
        if not isinstance(body, dict) or body.get('confirmed') is not True:
            raise HTTPException(status_code=400, detail='영향 범위를 확인하세요.')
        return JSONResponse(await call_control({
            'op': 'action-execute',
            'id': request.path_params['identifier'],
            'actor': request.state.session['login'],
        }))

    async def action_escalate(request: Request) -> Response:
        body = await read_json_body(request)
        if not isinstance(body, dict) or body.get('confirmed') is not True:
            raise HTTPException(status_code=400, detail='강제 종료(SIGKILL)는 2단계 확인이 필요합니다.')
        return JSONResponse(await call_control({
            'op': 'action-escalate',
            'id': request.path_params['identifier'],
            'confirmed': True,
            'actor': request.state.session['login'],
        }))

    async def action_status(request: Request) -> Response:
        return JSONResponse(await call_control({
            'op': 'action-status',
            'id': request.path_params['identifier'],
            'actor': request.state.session['login'],
        }))

    async def settings_view(request: Request) -> Response:
        return JSONResponse(await call_control({'op': 'settings'}))

    async def support_bundle(request: Request) -> Response:
        data = await call_control({'op': 'support-bundle'})
        return JSONResponse(
            data,
            headers={'Content-Disposition': 'attachment; filename="wrg-support-bundle.json"'},
        )

    async def config_request(request: Request) -> Response:
        return JSONResponse(await call_control({'op': 'config-request', 'id': request.query_params.get('id')}))

    async def settings_change(request: Request) -> Response:
        body = await read_json_body(request)
        if not isinstance(body, dict) or not isinstance(body.get('key'), str):
            raise HTTPException(status_code=400, detail='바꿀 설정과 값을 입력하세요.')
        val = body.get('value')
        if not (isinstance(val, (int, float, str, bool))):
            raise HTTPException(status_code=400, detail='바꿀 설정과 값을 입력하세요.')
        # Preserve strict type check for numeric rules; allow bool/str only for known extra keys.
        from .config import WEB_EXTRA_EDITABLE_KEYS
        if body['key'] not in WEB_EXTRA_EDITABLE_KEYS and (isinstance(val, bool) or not isinstance(val, (int, float))):
            raise HTTPException(status_code=400, detail='바꿀 설정과 숫자 값을 입력하세요.')
        return JSONResponse(await call_control({
            'op': 'config-change',
            'key': body['key'],
            'value': val,
            'actor': request.state.session['login'],
        }))

    async def settings_batch(request: Request) -> Response:
        body = await read_json_body(request)
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail='일괄 설정 요청 형식이 올바르지 않습니다.')
        changes = body.get('changes', {})
        disk_thresholds = body.get('disk_thresholds')
        if not isinstance(changes, dict):
            raise HTTPException(status_code=400, detail='changes는 객체여야 합니다.')
        if disk_thresholds is not None and not isinstance(disk_thresholds, dict):
            raise HTTPException(status_code=400, detail='disk_thresholds는 객체여야 합니다.')
        payload: dict[str, object] = {
            'op': 'config-batch',
            'changes': changes,
            'actor': request.state.session['login'],
        }
        if disk_thresholds is not None:
            payload['disk_thresholds'] = disk_thresholds
        return JSONResponse(await call_control(payload))

    async def disks(request: Request) -> Response:
        return JSONResponse(await call_control({'op': 'disks', 'force': request.query_params.get('force') == '1'}))

    async def docker_df(request: Request) -> Response:
        return JSONResponse(await call_control({'op': 'docker-df'}))

    async def service_memory(request: Request) -> Response:
        return JSONResponse(await call_control({'op': 'service-memory'}))

    async def audit(request: Request) -> Response:
        return JSONResponse(await call_control({'op': 'audit'}))

    async def summary(request: Request) -> Response:
        return JSONResponse(await call_control({'op': 'summary'}))

    # Single shared SSE fan-out hub for production mode (when sleep/stream_seconds are not overridden by tests).
    class _StreamHub:
        def __init__(self) -> None:
            self._subs: dict[asyncio.Queue[tuple[str, str]], bool] = {}
            self._task: asyncio.Task[None] | None = None
            self._last_summary: str | None = None
            self._last_metrics: str | None = None

        def subscribe(self, include_metrics: bool) -> asyncio.Queue[tuple[str, str]]:
            q: asyncio.Queue[tuple[str, str]] = asyncio.Queue(maxsize=8)
            self._subs[q] = include_metrics
            if self._last_summary is not None:
                q.put_nowait(('summary', self._last_summary))
            if include_metrics and self._last_metrics is not None:
                q.put_nowait(('metrics', self._last_metrics))
            if self._task is None or self._task.done():
                self._task = asyncio.create_task(self._run())
            return q

        def unsubscribe(self, q: asyncio.Queue[tuple[str, str]]) -> None:
            self._subs.pop(q, None)
            if not self._subs and self._task is not None and not self._task.done():
                self._task.cancel()

        def _broadcast(self, event: str, payload: str, *, metrics_only: bool = False) -> None:
            for q, wants_metrics in list(self._subs.items()):
                if metrics_only and not wants_metrics:
                    continue
                if q.full():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                try:
                    q.put_nowait((event, payload))
                except asyncio.QueueFull:
                    pass

        async def _run(self) -> None:
            metrics_at = 0.0
            try:
                while self._subs:
                    try:
                        data = await call_control({'op': 'summary'})
                        payload = json.dumps(data, ensure_ascii=False, sort_keys=True)
                    except (ServiceError, ServiceUnavailable) as exc:
                        payload = json.dumps({'error': str(exc)}, ensure_ascii=False)
                    except Exception:
                        payload = json.dumps({'error': '상태 스트림을 갱신하지 못했습니다.'}, ensure_ascii=False)
                    if payload != self._last_summary:
                        self._last_summary = payload
                        self._broadcast('summary', payload)
                    now_mono = time.monotonic()
                    any_metrics = any(self._subs.values())
                    if any_metrics and (metrics_at == 0.0 or now_mono - metrics_at >= 5.0):
                        metrics_at = now_mono
                        try:
                            mdata = await call_control({'op': 'monitor', 'force': False})
                            mpayload = json.dumps(mdata, ensure_ascii=False, sort_keys=True)
                            if mpayload != self._last_metrics:
                                self._last_metrics = mpayload
                                self._broadcast('metrics', mpayload, metrics_only=True)
                        except (ServiceError, ServiceUnavailable) as exc:
                            self._broadcast('metrics_error', json.dumps({'error': str(exc)}, ensure_ascii=False), metrics_only=True)
                        except Exception:
                            self._broadcast('metrics_error', json.dumps({'error': '메트릭 스트림을 갱신하지 못했습니다.'}, ensure_ascii=False), metrics_only=True)
                    await asyncio.sleep(STREAM_POLL_SECONDS)
            except asyncio.CancelledError:
                pass

    stream_hub = _StreamHub()

    async def stream(request: Request) -> Response:
        """Async multi-tab SSE stream for summary and optional live metrics."""
        include_metrics = request.query_params.get('metrics') == '1'
        if request.method == 'HEAD':
            return Response(status_code=200, media_type='text/event-stream',
                            headers={'X-Accel-Buffering': 'no'})

        if sleep is None and stream_seconds is None:
            async def shared_events():
                yield 'retry: 3000\n\n'
                queue = stream_hub.subscribe(include_metrics)
                try:
                    while True:
                        if await request.is_disconnected():
                            break
                        try:
                            ev, payload = await asyncio.wait_for(queue.get(), timeout=15.0)
                            yield f'event: {ev}\ndata: {payload}\n\n'
                        except asyncio.TimeoutError:
                            if await request.is_disconnected():
                                break
                            yield ': keep-alive\n\n'
                finally:
                    stream_hub.unsubscribe(queue)

            return StreamingResponse(
                shared_events(),
                media_type='text/event-stream',
                headers={'X-Accel-Buffering': 'no'},
            )

        async def events():
            yield 'retry: 3000\n\n'
            last_summary: str | None = None
            last_metrics: str | None = None
            started = time.monotonic()
            quiet_since = started
            metrics_at = 0.0
            while True:
                if stream_seconds is not None and time.monotonic() - started >= stream_seconds:
                    break
                if await request.is_disconnected():
                    break
                emitted = False
                try:
                    data = await call_control({'op': 'summary'})
                    payload = json.dumps(data, ensure_ascii=False, sort_keys=True)
                except (ServiceError, ServiceUnavailable) as exc:
                    payload = json.dumps({'error': str(exc)}, ensure_ascii=False)
                except Exception:
                    payload = json.dumps({'error': '상태 스트림을 갱신하지 못했습니다.'}, ensure_ascii=False)
                if payload != last_summary:
                    last_summary = payload
                    quiet_since = time.monotonic()
                    emitted = True
                    yield f'event: summary\ndata: {payload}\n\n'
                now_mono = time.monotonic()
                if include_metrics and (metrics_at == 0.0 or now_mono - metrics_at >= 5.0):
                    metrics_at = now_mono
                    try:
                        mdata = await call_control({'op': 'monitor', 'force': False})
                        mpayload = json.dumps(mdata, ensure_ascii=False, sort_keys=True)
                        if mpayload != last_metrics:
                            last_metrics = mpayload
                            quiet_since = now_mono
                            emitted = True
                            yield f'event: metrics\ndata: {mpayload}\n\n'
                    except (ServiceError, ServiceUnavailable) as exc:
                        yield f"event: metrics_error\ndata: {json.dumps({'error': str(exc)}, ensure_ascii=False)}\n\n"
                    except Exception:
                        yield f"event: metrics_error\ndata: {json.dumps({'error': '메트릭 스트림을 갱신하지 못했습니다.'}, ensure_ascii=False)}\n\n"
                if not emitted and now_mono - quiet_since >= 15.0:
                    quiet_since = now_mono
                    yield ': keep-alive\n\n'
                await do_sleep(STREAM_POLL_SECONDS)

        return StreamingResponse(
            events(),
            media_type='text/event-stream',
            headers={'X-Accel-Buffering': 'no'},
        )

    async def snooze(request: Request) -> Response:
        body = await read_json_body(request)
        if (not isinstance(body, dict) or isinstance(body.get('minutes'), bool)
                or not isinstance(body.get('minutes'), int)):
            raise HTTPException(status_code=400, detail='일시 정지 시간을 선택하세요.')
        return JSONResponse(await call_control({
            'op': 'snooze',
            'minutes': body['minutes'],
            'actor': request.state.session['login'],
        }))

    async def push_key(request: Request) -> Response:
        return JSONResponse(await call_control({'op': 'push-key'}))

    async def push_devices(request: Request) -> Response:
        return JSONResponse(await call_control({'op': 'push-devices'}))

    async def push_delete_device(request: Request) -> Response:
        await read_json_body(request)
        return JSONResponse(await call_control({
            'op': 'push-delete',
            'id': request.path_params['device_id'],
            'actor': request.state.session['login'],
        }))

    async def push_test_device(request: Request) -> Response:
        await read_json_body(request)
        return JSONResponse(await call_control({
            'op': 'push-test-device',
            'id': request.path_params['device_id'],
            'actor': request.state.session['login'],
        }))

    async def push_subscribe(request: Request) -> Response:
        body = await read_json_body(request)
        if not isinstance(body, dict) or not isinstance(body.get('subscription'), dict):
            raise HTTPException(status_code=400, detail='푸시 구독 정보가 필요합니다.')
        return JSONResponse(await call_control({
            'op': 'push-subscribe',
            'subscription': body['subscription'],
            'label': str(body.get('label', ''))[:80],
            'actor': request.state.session['login'],
        }))

    async def push_status(request: Request) -> Response:
        body = await read_json_body(request)
        if not isinstance(body, dict) or not isinstance(body.get('subscription'), dict):
            raise HTTPException(status_code=400, detail='확인할 푸시 구독 정보가 필요합니다.')
        return JSONResponse(await call_control({
            'op': 'push-status',
            'subscription': body['subscription'],
        }))

    async def push_unsubscribe(request: Request) -> Response:
        body = await read_json_body(request)
        if not isinstance(body, dict) or not isinstance(body.get('endpoint'), str):
            raise HTTPException(status_code=400, detail='해제할 구독이 필요합니다.')
        return JSONResponse(await call_control({
            'op': 'push-unsubscribe',
            'endpoint': body['endpoint'],
            'actor': request.state.session['login'],
        }))

    async def push_test(request: Request) -> Response:
        await read_json_body(request)
        return JSONResponse(await call_control({
            'op': 'push-test',
            'actor': request.state.session['login'],
        }))

    async def logs(request: Request) -> Response:
        try:
            lines = int(request.query_params.get('lines', '200'))
        except ValueError:
            lines = 200
        payload: dict[str, object] = {
            'op': 'logs',
            'id': request.path_params['identifier'],
            'lines': lines,
        }
        container = request.query_params.get('container')
        if container:
            payload['container'] = container
        since = request.query_params.get('since')
        if since:
            payload['since'] = since
        return JSONResponse(await call_control(payload))

    async def logs_stream(request: Request) -> Response:
        """Real-time SSE log follower with optional container selector."""
        identifier = request.path_params['identifier']
        try:
            lines = int(request.query_params.get('lines', '100'))
        except ValueError:
            lines = 100
        container = request.query_params.get('container') or None

        async def events():
            yield 'retry: 3000\n\n'
            started = time.monotonic()
            quiet_since = started
            req: dict[str, object] = {'op': 'logs', 'id': identifier, 'lines': lines}
            if container:
                req['container'] = container
            try:
                initial = await call_control(req)
                cursor_ts = initial.get('fetched_at') if isinstance(initial, dict) else time.time()
                init_text = initial.get('text', '') if isinstance(initial, dict) else ''
                yield f"event: init\ndata: {json.dumps(initial, ensure_ascii=False)}\n\n"
            except (ServiceError, ServiceUnavailable) as exc:
                yield f"event: error\ndata: {json.dumps({'error': str(exc)}, ensure_ascii=False)}\n\n"
                return
            except Exception:
                yield f"event: error\ndata: {json.dumps({'error': '로그 스트림을 시작하지 못했습니다.'}, ensure_ascii=False)}\n\n"
                return
            last_ts = float(cursor_ts or time.time())
            recent_lines: deque[str] = deque(init_text.splitlines()[-256:], maxlen=256)
            while True:
                if stream_seconds is not None and time.monotonic() - started >= stream_seconds:
                    break
                if await request.is_disconnected():
                    break
                await do_sleep(LOG_STREAM_POLL_SECONDS)
                if await request.is_disconnected():
                    break
                # Overlap by 1s to avoid missing sub-second lines, then deduplicate against recent_lines.
                since_dt = datetime.fromtimestamp(max(0.0, last_ts - 1.0), tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
                poll_req: dict[str, object] = {'op': 'logs', 'id': identifier, 'lines': 120, 'since': since_dt}
                if container:
                    poll_req['container'] = container
                try:
                    data = await call_control(poll_req)
                    text = data.get('text', '') if isinstance(data, dict) else ''
                    fetched = float((data.get('fetched_at') if isinstance(data, dict) else None) or time.time())
                    last_ts = max(last_ts, fetched)
                    new_lines: list[str] = []
                    if text:
                        recent_set = set(recent_lines)
                        for line in text.splitlines():
                            if line and line not in recent_set:
                                new_lines.append(line)
                                recent_lines.append(line)
                                recent_set.add(line)
                    if new_lines:
                        quiet_since = time.monotonic()
                        chunk_text = '\n'.join(new_lines)
                        yield f"event: chunk\ndata: {json.dumps({'text': chunk_text, 'fetched_at': fetched}, ensure_ascii=False)}\n\n"
                    elif time.monotonic() - quiet_since >= 15.0:
                        quiet_since = time.monotonic()
                        yield ': keep-alive\n\n'
                except (ServiceError, ServiceUnavailable) as exc:
                    yield f"event: error\ndata: {json.dumps({'error': str(exc)}, ensure_ascii=False)}\n\n"
                    break
                except Exception:
                    yield f"event: error\ndata: {json.dumps({'error': '로그 스트림 조회 중 오류가 발생했습니다.'}, ensure_ascii=False)}\n\n"
                    break

        return StreamingResponse(
            events(),
            media_type='text/event-stream',
            headers={'X-Accel-Buffering': 'no'},
        )

    async def register(request: Request) -> Response:
        body = await read_json_body(request)
        if not isinstance(body, dict) or not isinstance(body.get('key'), str):
            raise HTTPException(status_code=400, detail='등록 대상을 선택하세요.')
        payload: dict[str, object] = {
            'op': 'register',
            'key': body['key'],
            'actor': request.state.session['login'],
        }
        for field in ('name', 'url'):
            if field in body:
                payload[field] = body[field]
        return JSONResponse(await call_control(payload))

    async def service_update(request: Request) -> Response:
        body = await read_json_body(request)
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail='변경할 이름 또는 URL을 입력하세요.')
        payload: dict[str, object] = {
            'op': 'service-update',
            'id': request.path_params['identifier'],
            'actor': request.state.session['login'],
        }
        for field in ('name', 'url'):
            if field in body:
                payload[field] = body[field]
        return JSONResponse(await call_control(payload))

    async def action(request: Request) -> Response:
        body = await read_json_body(request)
        if not isinstance(body, dict) or not isinstance(body.get('action'), str):
            raise HTTPException(status_code=400, detail='작업을 선택하세요.')
        return JSONResponse(await call_control({
            'op': 'action',
            'id': request.path_params['identifier'],
            'action': body['action'],
            'confirmed': body.get('confirmed') is True,
            'actor': request.state.session['login'],
        }))

    routes = [
        Route('/healthz', health, methods=['GET', 'HEAD']),
        Route('/', index, methods=['GET', 'HEAD']),
        Route('/sw.js', service_worker, methods=['GET', 'HEAD']),
        Route('/assets/{path:path}', static_asset, methods=['GET', 'HEAD']),
        Route('/api/bootstrap', bootstrap, methods=['GET']),
        Route('/api/services', service_list, methods=['GET']),
        Route('/api/discover', discover, methods=['GET']),
        Route('/api/monitor', monitor, methods=['GET']),
        Route('/api/history', history, methods=['GET']),
        Route('/api/attribution', attribution, methods=['GET']),
        Route('/api/session-history', session_history, methods=['GET']),
        Route('/api/alerts', alerts, methods=['GET']),
        Route('/api/incidents', incidents, methods=['GET']),
        Route('/api/targets/{identifier}', target_detail, methods=['GET']),
        Route('/api/incidents/{identifier}/decision', incident_decision, methods=['POST']),
        Route('/api/actions/preview', action_preview, methods=['POST']),
        Route('/api/actions/{identifier}/execute', action_execute, methods=['POST']),
        Route('/api/actions/{identifier}/escalate', action_escalate, methods=['POST']),
        Route('/api/actions/{identifier}', action_status, methods=['GET']),
        Route('/api/settings', settings_view, methods=['GET']),
        Route('/api/support-bundle', support_bundle, methods=['GET']),
        Route('/api/settings/request', config_request, methods=['GET']),
        Route('/api/settings/change', settings_change, methods=['POST']),
        Route('/api/settings/batch', settings_batch, methods=['POST']),
        Route('/api/disks', disks, methods=['GET']),
        Route('/api/docker-df', docker_df, methods=['GET']),
        Route('/api/service-memory', service_memory, methods=['GET']),
        Route('/api/audit', audit, methods=['GET']),
        Route('/api/summary', summary, methods=['GET']),
        Route('/api/stream', stream, methods=['GET', 'HEAD']),
        Route('/api/alerts/snooze', snooze, methods=['POST']),
        Route('/api/push/key', push_key, methods=['GET']),
        Route('/api/push/devices', push_devices, methods=['GET']),
        Route('/api/push/devices/{device_id}/delete', push_delete_device, methods=['POST']),
        Route('/api/push/devices/{device_id}/test', push_test_device, methods=['POST']),
        Route('/api/push/subscribe', push_subscribe, methods=['POST']),
        Route('/api/push/status', push_status, methods=['POST']),
        Route('/api/push/unsubscribe', push_unsubscribe, methods=['POST']),
        Route('/api/push/test', push_test, methods=['POST']),
        Route('/api/services/{identifier}/logs', logs, methods=['GET']),
        Route('/api/services/{identifier}/logs/stream', logs_stream, methods=['GET']),
        Route('/api/services/register', register, methods=['POST']),
        Route('/api/services/{identifier}/update', service_update, methods=['POST']),
        Route('/api/services/{identifier}/action', action, methods=['POST']),
    ]

    async def handle_http_exc(request: Request, exc: HTTPException) -> Response:
        return _error_response(request, exc.status_code, str(exc.detail or '요청을 처리할 수 없습니다.'))

    async def handle_service_unavailable(request: Request, exc: ServiceUnavailable) -> Response:
        return _security_headers(JSONResponse({'error': str(exc)}, status_code=503))

    async def handle_service_error(request: Request, exc: ServiceError) -> Response:
        return _security_headers(JSONResponse(
            {'error': str(exc), 'code': exc.code},
            status_code=ERROR_STATUSES.get(exc.code, 400),
        ))

    class _AuthAndSecurityMiddleware:
        def __init__(self, asgi_app):
            self.asgi_app = asgi_app

        async def __call__(self, scope, receive, send):
            if scope.get('type') != 'http':
                await self.asgi_app(scope, receive, send)
                return

            request = Request(scope, receive)
            path = request.url.path
            client_host = request.client.host if request.client else ''
            is_healthz = path == '/healthz' and (
                client_host in ('127.0.0.1', '::1') or _is_unix_transport(scope)
            )

            set_cookie_header: bytes | None = None
            if not is_healthz:
                host_header = (request.headers.get('host') or '').lower()
                if not _is_unix_transport(scope) or host_header not in (allowed_host, 'localhost'):
                    resp = _error_response(request, 403, f'Tailscale에 연결한 뒤 {origin} 주소로 접속하세요.')
                    await resp(scope, receive, send)
                    return

                login = request.headers.get('tailscale-user-login', '')
                if login not in allowed_logins:
                    resp = _error_response(request, 403, '본인 Tailscale 계정으로 연결한 기기에서만 사용할 수 있습니다.')
                    await resp(scope, receive, send)
                    return

                sess = _load_session(secret_key, request.cookies.get(SESSION_COOKIE_NAME))
                now_ts = int(time.time())
                if sess.get('login') != login or not isinstance(sess.get('csrf'), str):
                    sess = {
                        'login': login,
                        'csrf': secrets.token_urlsafe(32),
                        'exp': now_ts + SESSION_LIFETIME_SECONDS,
                    }
                    signed = _sign_session(secret_key, sess)
                    set_cookie_header = (
                        f'{SESSION_COOKIE_NAME}={signed}; Max-Age={SESSION_LIFETIME_SECONDS}; '
                        'Path=/; HttpOnly; Secure; SameSite=Strict'
                    ).encode('latin-1')
                elif sess.get('exp', 0) - now_ts < SESSION_LIFETIME_SECONDS // 2:
                    # Sliding session renewal keeps the same CSRF token so long-lived tabs stay valid.
                    sess = {**sess, 'exp': now_ts + SESSION_LIFETIME_SECONDS}
                    signed = _sign_session(secret_key, sess)
                    set_cookie_header = (
                        f'{SESSION_COOKIE_NAME}={signed}; Max-Age={SESSION_LIFETIME_SECONDS}; '
                        'Path=/; HttpOnly; Secure; SameSite=Strict'
                    ).encode('latin-1')
                scope.setdefault('state', {})['session'] = sess

                if request.method not in ('GET', 'HEAD', 'OPTIONS'):
                    token = request.headers.get('x-csrf-token', '')
                    content_type = (request.headers.get('content-type') or '').split(';', 1)[0].strip().lower()
                    if (request.headers.get('origin') != origin
                            or content_type != 'application/json'
                            or not hmac.compare_digest(token, sess.get('csrf', ''))):
                        resp = _error_response(request, 403, '요청을 확인할 수 없습니다. 화면을 새로고침한 뒤 다시 시도하세요.')
                        await resp(scope, receive, send)
                        return

            async def send_with_headers(message):
                if message.get('type') == 'http.response.start':
                    raw_headers = list(message.get('headers', []))
                    existing = {k.lower() for k, _ in raw_headers}
                    defaults = [
                        (b'cache-control', b'no-store'),
                        (b'x-content-type-options', b'nosniff'),
                        (b'x-frame-options', b'DENY'),
                        (b'referrer-policy', b'no-referrer'),
                        (b'content-security-policy', CSP.encode('latin-1')),
                    ]
                    for k, v in defaults:
                        if k not in existing:
                            raw_headers.append((k, v))
                    if set_cookie_header is not None:
                        raw_headers.append((b'set-cookie', set_cookie_header))
                    message = {**message, 'headers': raw_headers}
                await send(message)

            await self.asgi_app(scope, receive, send_with_headers)

    app = Starlette(
        routes=routes,
        middleware=[Middleware(_AuthAndSecurityMiddleware)],
        exception_handlers={
            HTTPException: handle_http_exc,
            ServiceUnavailable: handle_service_unavailable,
            ServiceError: handle_service_error,
        },
    )

    return app
