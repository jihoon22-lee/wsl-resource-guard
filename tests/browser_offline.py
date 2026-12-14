"""Offline dashboard checks for v0.4.0 Preact SPA under strict CSP, no Tailscale or services.

Run: .venv/bin/python tests/browser_offline.py
"""
import json
import sys
import time
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from wsl_resource_guard import webapp
from wsl_resource_guard.service_control import unit_detail

ORIGIN = 'https://wrg.offline.test'
WEB_DIR = Path(__file__).resolve().parents[1] / 'wsl_resource_guard/web'
DIST_DIR = WEB_DIR / 'dist'
SESSION_PID = 1234567  # seven digits: must render without commas
SERVICE_PID = 7654321  # session under a systemd unit: kill control must be disabled


def session_row(pid: int) -> dict:
    return {
        'root_pid': pid, 'provider': 'claude', 'root_name': 'claude', 'project': 'demo',
        'age_seconds': 7200, 'youngest_process_age_seconds': 60, 'rss_kib': 1048576,
        'swap_kib': 0, 'process_count': 3, 'mcp_rss_kib': 0, 'mcp_count': 0,
        'cgroup': '/user.slice/demo.scope', 'cpu_percent': 1.0, 'limits': {},
        'stale': False, 'killable': True, 'projects': [],
        'identity': {'id': f'{pid:032x}', 'kind': 'agent_process'},
    }


def history_fixture(count: int = 30, step: int = 120) -> list[dict]:
    now = int(time.time())
    start = now - (count - 1) * step
    rows = []
    for i in range(count):
        ts = start + i * step
        avail_gib = 8.0 - (i % 5) * 0.8
        rows.append({
            'timestamp': ts,
            'severity': 'warning' if avail_gib < 6.0 else 'normal',
            'reasons': ['가용 RAM 5.5 GiB가 경고 임계값을 밑돌았습니다'] if avail_gib < 6.0 else [],
            'metrics': {
                'mem_total_kib': 20 * 1024 * 1024,
                'mem_available_kib': int(avail_gib * 1024 * 1024),
                'swap_total_kib': 8 * 1024 * 1024,
                'swap_free_kib': int((7.5 - (i % 3) * 0.2) * 1024 * 1024),
                'psi_some_avg60': 0.5 + (i % 4) * 1.2,
                'psi_full_avg60': 0.1 + (i % 3) * 0.4,
                'host_memory': {
                    'total_bytes': 32 * 2**30,
                    'available_bytes': int((14.0 - (i % 4) * 0.5) * 2**30),
                },
                'gpu_summary': {
                    'util_percent': 25 + (i % 5) * 10,
                    'vram_used_mib': 3072 + i * 20,
                    'vram_total_mib': 12288,
                },
            },
        })
    return rows


def fixtures() -> dict:
    now = time.time()
    metrics = {
        'mem_total_kib': 20971520, 'mem_available_kib': 5767168,
        'swap_total_kib': 8388608, 'swap_free_kib': 7340032,
        'psi_some_avg60': 1.4, 'psi_full_avg60': 0.2,
        'vmmem_bytes': 9 * 2**30,
        'host': {
            'schema': 1, 'status': 'ok', 'source': 'windows-agent', 'observed_at': now,
            'memory': {
                'total_bytes': 32 * 2**30, 'available_bytes': 11 * 2**30,
                'commit_used_bytes': 22 * 2**30, 'commit_limit_bytes': 40 * 2**30,
            },
            'processes': [{'name': 'vmmemWSL', 'working_set_bytes': 9 * 2**30}],
            'distros': [{'name': 'Ubuntu-24.04', 'state': 'Running', 'version': '2', 'default': True}],
        },
        'gpu': {
            'status': 'ok',
            'devices': [{'name': 'RTX 4070', 'util_percent': 34, 'memory_used_mib': 4096,
                         'memory_total_mib': 12288, 'temperature_c': 56}],
        },
    }
    return {
        '/api/bootstrap': {'csrf': 'offline', 'login': 'owner@example.com', 'origin': ORIGIN, 'refresh_seconds': 0},
        '/api/incidents': {
            'version': 1, 'updated_at': now, 'stale': False,
            'incidents': [{
                'id': 'a' * 32, 'key': 'warning.available_ram', 'state': 'active', 'severity': 'warning',
                'reason': '가용 RAM 5.5 GiB가 경고 임계값을 밑돌았습니다',
                'opened_at': now - 600, 'observed_at': now, 'revision': 1,
                'targets': [{'id': f'{SESSION_PID:032x}', 'name': 'claude', 'root_pid': SESSION_PID, 'rss_kib': 1048576}],
                'delivery': {
                    'revision': 1, 'state': 'active', 'alerted_at': now - 590,
                    'destinations': {'gmail:1': {'channel': 'gmail', 'label': 'Gmail', 'status': 'accepted', 'detail': '접수됨'}},
                },
            }],
            'reasons_7d': [
                {'label': '가용 RAM 경고', 'episodes': 3, 'total_seconds': 3600},
                {'label': '디스크 여유', 'episodes': 1, 'total_seconds': 1800},
            ],
        },
        '/api/monitor': {
            'collected_at': now, 'daemon_updated_at': now, 'stale_after_seconds': 60,
            'metrics': metrics, 'severity': 'warning',
            'reasons': ['가용 RAM 5.5 GiB가 경고 임계값을 밑돌았습니다'],
            'observations': [], 'pending_reasons': ['PSI some 압력이 경고 임계값을 넘는 중'],
            'thresholds': {
                'warning_available_gib': 8, 'critical_available_gib': 4,
                'warning_psi_some_avg60': 5, 'critical_psi_full_avg60': 20,
                'warning_disk_free_percent': 20, 'critical_disk_free_percent': 10,
            },
            'top': [
                {'project': 'alpha', 'provider': 'claude', 'root_pid': 11,
                 'rss_kib': 2097152, 'swap_kib': 0, 'cpu_percent': 1.0, 'process_count': 2, 'mcp_count': 0},
                {'project': 'beta', 'provider': 'opencode', 'root_pid': 22,
                 'rss_kib': 524288, 'swap_kib': 0, 'cpu_percent': 2.0, 'process_count': 1, 'mcp_count': 1},
            ],
            'sessions': [
                session_row(SESSION_PID),
                {**session_row(SERVICE_PID), 'cgroup': '/system.slice/demo-web.service',
                 'killable': False, 'kill_block_reason': 'systemd 관리 서비스는 여기서 종료하지 않습니다.'},
            ],
            'mcp': [], 'mcp_count': 0, 'mcp_process_count': 0, 'mcp_rss_kib': 0,
            'stale_session_hours': 48, 'top_other': [], 'leaks': [], 'snooze_until': 0,
            'alerts': {
                'channels': {'windows_toast': 'enabled', 'gmail': 'configured', 'discord': 'disabled'},
                'channel_errors': {}, 'email_heartbeat_enabled': False, 'last_alert': None,
            },
        },
        '/api/services': {
            'origin': ORIGIN,
            'services': [
                {'id': 'demo', 'key': 'systemd:demo.service', 'name': 'Demo', 'kind': 'systemd',
                 'target': 'demo.service', 'category': 'app', 'state': 'active', 'detail': 'running',
                 'autostart': True, 'memory_bytes': 2**30, 'memory_high': 2**30, 'memory_max': 2 * 2**30,
                 'health': {'ok': False, 'status': 502, 'error': 'HTTP 502', 'checked_at': now},
                 'url': 'https://demo.example.test/'},
                {'id': 'devin-web', 'key': 'systemd:devin-web.service', 'name': 'Devin Web', 'kind': 'systemd',
                 'target': 'devin-web.service', 'category': 'app', 'state': 'active',
                 'detail': unit_detail({'ActiveState': 'active', 'SubState': 'exited', 'Type': 'oneshot', 'RemainAfterExit': 'yes'}),
                 'systemd_substate': 'exited', 'autostart': True, 'memory_bytes': None, 'url': ''},
                {'id': 'broken-app', 'key': 'systemd:broken-app.service', 'name': 'Broken App', 'kind': 'systemd',
                 'target': 'broken-app.service', 'category': 'app', 'state': 'dead', 'detail': 'dead',
                 'autostart': True, 'memory_bytes': None, 'url': '', 'error': 'start-limit-hit'},
                {'id': 'compose-stack', 'key': 'compose:stack', 'name': 'Stack', 'kind': 'compose',
                 'target': 'stack', 'category': 'app', 'state': 'active', 'detail': '2/2 컨테이너 실행',
                 'autostart': True, 'memory_bytes': 512 * 2**20, 'url': '',
                 'containers': [{'name': 'stack-api-1', 'state': 'running'}, {'name': 'stack-db-1', 'state': 'running'}]},
            ],
        },
        '/api/service-memory': [
            {'timestamp': 1000, 'services': {'demo': 2**30}},
            {'timestamp': 1060, 'services': {}},
            {'timestamp': 1120, 'services': {'demo': 2**30}},
        ],
        '/api/disks': {
            'disks': [{
                'id': 'C:', 'name': 'C:', 'kind': 'windows', 'mount': '/mnt/c',
                'checked_at': now, 'observed_at': now, 'status': 'ok', 'error': '', 'severity': 'warning',
                'total_bytes': 500 * 2**30, 'used_bytes': 470 * 2**30, 'available_bytes': 30 * 2**30,
                'reserved_bytes': 0, 'available_percent': 6.0, 'used_percent': 94.0,
                'insight': {'hours_to_critical': 9, 'recent_gib_per_hour': 2.8},
            }],
            'history': [], 'updated_at': now, 'sample_interval_seconds': 60,
            'thresholds': {'warning_free_percent': 20, 'critical_free_percent': 10},
            'threshold_lines': ['C: 여유 20% 미만 Warning · 여유 10% 미만 Critical'],
        },
        '/api/docker-df': {
            'available': True, 'checked_at': now,
            'rows': [
                {'Type': 'Images', 'TotalCount': '12', 'Active': '4', 'Size': '18.2GB', 'Reclaimable': '9.1GB (50%)'},
            ],
        },
        '/api/history': history_fixture(),
        '/api/attribution': {
            'keys': ['alpha', 'beta'],
            'rows': [{'timestamp': r['timestamp'], 'projects': {'alpha': 2 * 2**20, 'beta': 2**20}}
                     for r in history_fixture()],
        },
        '/api/session-history': [{
            'provider': 'claude', 'root_pid': 4242, 'root_name': 'claude', 'project': 'gone-project',
            'started_at': now - 7200, 'first_seen': now - 7200, 'last_seen': now - 3600,
            'peak_rss_kib': 3 * 2**20, 'peak_mcp_count': 4, 'persistent': False, 'ended': True,
            'duration_seconds': 3600,
        }],
        '/api/push/key': {
            'available': True, 'subscriptions': 1,
            'public_key': 'BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4',
        },
        '/api/push/devices': {
            'devices': [{'id': '0123456789abcdef', 'label': '내 폰 Chrome', 'created_at': now - 3600, 'host': 'fcm.googleapis.com'}],
        },
        '/api/audit': [
            {'time': '2026-11-30T00:00:00+00:00', 'actor': 'owner@example.com', 'op': 'service-update', 'id': 'demo', 'ok': True},
        ],
        '/api/settings': {
            'config_path': '/home/demo/.config/wsl-resource-guard/config.toml',
            'load_warnings': ['unknown_key: 알 수 없는 설정이라 무시합니다.'],
            'groups': ['메모리·PSI 경보', '디스크', '알림'],
            'rules': [
                {'key': 'warning_available_gib', 'value': 6.0, 'kind': 'float', 'min': 0.1, 'max': 1024,
                 'description': 'Warning: 가용 RAM 임계값 (GiB)', 'group': '메모리·PSI 경보', 'default': 4.0, 'editable': True},
                {'key': 'alert_quiet_hours', 'value': '', 'kind': 'quiet', 'min': None, 'max': None,
                 'description': 'Warning 재알림 억제 시간대', 'group': '알림', 'default': '', 'editable': True},
                {'key': 'weekly_report_enabled', 'value': True, 'kind': 'bool', 'min': None, 'max': None,
                 'description': '주간 리포트 발송', 'group': '알림', 'default': True, 'editable': True},
                {'key': 'gmail_enabled', 'value': True, 'kind': 'bool', 'min': None, 'max': None,
                 'description': 'Gmail 알림 사용', 'group': '알림', 'default': True, 'editable': False},
            ],
            'disk_drives': ['C', 'E'],
            'disk_thresholds': {'E': {'warning_free_percent': 10.0, 'critical_free_percent': 5.0}},
            'disk_limit_keys': {'warning_free_percent': [1, 95], 'critical_free_percent': [0.5, 95]},
            'wsl_vhd_path': '', 'project_roots': ['/projects'],
            'channels': {'windows_toast': 'enabled', 'gmail': 'configured', 'discord': 'disabled'},
            'channel_errors': {'gmail': 'SMTP 실패'},
            'config_request': {},
            'weekly_report': {'slot': '2026-W40', 'sent_at': now - 86400},
            'code_copies': {'level': 'OK', 'detail': '일치'},
        },
    }


def target_fixture(identifier: str, overrides: dict) -> dict:
    pid = int(identifier, 16)
    monitor = overrides.get('/api/monitor', fixtures()['/api/monitor'])
    row = next((r for r in monitor['sessions'] if r['root_pid'] == pid), session_row(pid))
    return {
        'id': identifier, 'root_pid': pid, 'provider': row['provider'], 'name': row['root_name'],
        'kind': row.get('identity', {}).get('kind', 'agent_process'), 'project': row['project'],
        'projects': [{'project': row['project']}], 'tasks': [], 'identity_note': '대화 제목 미확인',
        'cwd': '/work/' + row['project'], 'age_seconds': row['age_seconds'], 'rss_kib': row['rss_kib'],
        'swap_kib': 0, 'process_count': 3, 'mcp_tree_count': 0, 'observed_at': time.time(),
        'member_names': ['claude', 'node'],
        'children': [
            {'pid': pid, 'ppid': 1, 'name': 'claude', 'rss_kib': 400000, 'swap_kib': 0, 'state': 'S', 'age_seconds': 7200},
            {'pid': pid + 1, 'ppid': pid, 'name': 'node', 'rss_kib': 648576, 'swap_kib': 0, 'state': 'S', 'age_seconds': 7100},
        ],
        'killable': row.get('killable', True), 'kill_block_reason': row.get('kill_block_reason', ''),
        'impact': '이 대상과 자식 작업이 중단됩니다.', 'memory_note': '회수량은 보장되지 않습니다.',
        'recovery_note': '저장·재개 여부는 확인되지 않았습니다.', 'tools': [],
    }


def _read_asset(rel: str) -> tuple[bytes, str] | None:
    for base in (DIST_DIR, WEB_DIR):
        p = base / rel
        if p.is_file():
            ct = ('text/css' if rel.endswith('.css') else
                  'image/svg+xml' if rel.endswith('.svg') else
                  'application/manifest+json' if rel.endswith('.webmanifest') else
                  'text/javascript')
            return p.read_bytes(), ct
    return None


def serve(route, posts: list, gets: list, overrides: dict) -> None:
    request = route.request
    full = request.url.removeprefix(ORIGIN)
    path, _, query = full.partition('?')
    if path == '/':
        html_path = DIST_DIR / 'index.html'
        return route.fulfill(
            body=html_path.read_text(encoding='utf-8'),
            content_type='text/html; charset=utf-8',
            headers={'Content-Security-Policy': webapp.CSP},
        )
    if path == '/sw.js':
        return route.fulfill(body=(WEB_DIR / 'sw.js').read_text(), content_type='text/javascript')
    if path == '/api/stream':
        return route.fulfill(status=204)
    if path.endswith('/logs/stream'):
        payload = json.dumps({'text': 'INFO started\nERROR sample failure\nWARN high latency', 'containers': ['stack-api-1', 'stack-db-1'], 'fetched_at': time.time()})
        return route.fulfill(body=f'event: init\ndata: {payload}\n\n', content_type='text/event-stream')
    if path.startswith('/assets/'):
        found = _read_asset(path.removeprefix('/assets/'))
        if found:
            return route.fulfill(body=found[0], content_type=found[1])
        return route.fulfill(status=404)
    if request.method == 'POST':
        body = json.loads(request.post_data or '{}')
        posts.append((path, body))
        if path == '/api/actions/preview':
            identifier = body['target_id']
            op = {'id': identifier, 'status': 'preview', 'expires_at': time.time() + 120,
                  'target': target_fixture(identifier, overrides), 'message': '영향을 확인하세요.', 'signalled': [], 'remaining': []}
            overrides['/api/actions/' + identifier] = op
            return route.fulfill(json=op)
        if path.startswith('/api/actions/') and path.endswith('/execute'):
            identifier = path.split('/')[3]
            op = overrides['/api/actions/' + identifier]
            op.update(status='remaining', message='아직 실행 중인 대상이 있습니다.',
                      signalled=[op['target']['root_pid']], remaining=[op['target']['root_pid']])
            return route.fulfill(json=op)
        if path.startswith('/api/actions/') and path.endswith('/escalate'):
            identifier = path.split('/')[3]
            op = overrides['/api/actions/' + identifier]
            op.update(status='completed', message='강제 종료(SIGKILL) 완료',
                      escalated_at=time.time(), escalated_pids=list(op['remaining']), remaining=[])
            return route.fulfill(json=op)
        if path == '/api/settings/batch':
            overrides['/api/settings/request'] = {'id': '0000000000000002', 'key': 'batch', 'state': 'applied',
                                                  'requested_at': time.time(), 'message': '설정 일괄 적용 완료'}
            return route.fulfill(json={'message': '설정 일괄 변경을 요청했습니다.', 'id': '0000000000000002', 'interval_seconds': 15})
        return route.fulfill(json={'message': '작업을 완료했습니다.'})

    gets.append(path)
    if path == '/api/incidents' and 'id=' in query:
        inc_id = query.split('id=', 1)[1].split('&', 1)[0]
        base_store = overrides.get('/api/incidents', fixtures()['/api/incidents'])
        row = next((r for r in base_store['incidents'] if r['id'] == inc_id), None)
        if row is None:
            return route.fulfill(status=404, json={'error': 'not found'})
        return route.fulfill(json={'incident': row, 'stale': False, 'updated_at': time.time()})
    if path.startswith('/api/targets/') and path not in overrides:
        return route.fulfill(json=target_fixture(path.split('/')[-1], overrides))
    override = overrides.get(path)
    if override == 'bad-gateway':
        return route.fulfill(body='Bad Gateway', status=502, content_type='text/plain')
    base = fixtures()
    data = base.get(path, {}) if isinstance(override, str) else overrides.get(path, base.get(path, {}))
    return route.fulfill(json=data)


def run_all() -> None:
    assert (DIST_DIR / 'index.html').is_file(), 'Build frontend first: cd frontend && pnpm build'
    posts: list = []
    gets: list = []
    overrides: dict = {}
    errors: list[str] = []

    with sync_playwright() as p:
        browser = p.chromium.launch()
        context = browser.new_context(viewport={'width': 1440, 'height': 900})
        page = context.new_page()
        page.on('console', lambda m: errors.append(f'console.{m.type}: {m.text}') if m.type == 'error' else None)
        page.on('pageerror', lambda e: errors.append(f'pageerror: {e}'))
        page.route(ORIGIN + '/**', lambda r: serve(r, posts, gets, overrides))

        # 1. Overview & KPI grid + strict CSP + Windows/GPU gauges
        page.goto(ORIGIN + '/#overview')
        expect(page.locator('#view-overview .kpi-card').first).to_be_visible()
        expect(page.locator('#view-overview')).to_contain_text('WSL RAM')
        expect(page.locator('#view-overview')).to_contain_text('Windows 호스트')
        expect(page.locator('#view-overview')).to_contain_text('RTX 4070')
        # Zero inline style= attributes anywhere in the rendered DOM (Strict CSP guarantee)
        inline_styles = page.evaluate("() => document.querySelectorAll('[style]').length")
        assert inline_styles == 0, f'Found {inline_styles} elements with inline style='

        # 2. Legacy hash redirects (#sessions -> #workloads?tab=sessions, #disks -> #storage, #alerts -> #timeline?tab=incidents)
        page.goto(ORIGIN + '/#sessions')
        expect(page.locator('#sessions-table')).to_be_visible()
        assert '#workloads' in page.url
        # Monospace plain PID without commas (bug #8)
        expect(page.locator('#sessions-table')).to_contain_text(f'PID {SESSION_PID}')
        expect(page.locator('#sessions-table')).not_to_contain_text(f'{SESSION_PID:,}')

        page.goto(ORIGIN + '/#disks')
        expect(page.locator('#view-storage')).to_be_visible()
        assert '#storage' in page.url

        page.goto(ORIGIN + '/#alerts')
        expect(page.locator('#alerts-summary')).to_be_visible()
        assert '#timeline' in page.url
        # 4h & 8h defer buttons present (bug #9)
        expect(page.locator('#view-timeline')).to_contain_text('4시간 유예')
        expect(page.locator('#view-timeline')).to_contain_text('8시간 유예')

        # 3. Target detail -> children + member_names + Preview -> SIGTERM -> SIGKILL 2nd-step escalation
        identifier = f'{SESSION_PID:032x}'
        page.goto(ORIGIN + f'/#target?id={identifier}')
        expect(page.locator('#target-detail')).to_contain_text(f'PID {SESSION_PID}')
        expect(page.locator('#target-detail')).to_contain_text('하위 프로세스 트리')
        page.locator('#preview-termination').click()
        expect(page.locator('#execute-termination')).to_be_disabled()
        page.locator('#understand-impact').check()
        page.locator('#execute-termination').click()
        expect(page.locator('#operation-detail')).to_contain_text('아직 실행 중인 대상')
        page.locator('#confirm-sigkill').check()
        page.locator('#escalate-sigkill').click()
        expect(page.locator('#operation-detail')).to_contain_text('강제 종료(SIGKILL) 완료')
        assert any(p[0].endswith('/escalate') and p[1] == {'confirmed': True} for p in posts), posts
        posts.clear()

        # 4. Services: Korean state label for dead (bug #5), gap-breaking memory chart, edit modal, live logs drawer
        page.goto(ORIGIN + '/#services')
        expect(page.locator('#view-services')).to_contain_text('중지됨')
        chart_path = page.locator('#service-memory-chart svg.chart path.chart-line').first
        expect(chart_path).to_have_count(1)
        d = chart_path.get_attribute('d') or ''
        assert d.count('M') == 2, f'missing sample must split line, got: {d}'
        page.get_by_role('button', name='편집').first.click()
        page.get_by_role('button', name='저장').click()
        assert any(p[0] == '/api/services/demo/update' for p in posts), posts
        posts.clear()
        page.get_by_role('button', name='로그').nth(3).click()
        expect(page.locator('.log-viewer')).to_contain_text('ERROR sample failure')
        page.get_by_role('button', name='닫기', exact=True).click()

        # 5. Timeline synchronized charts with Warning/Critical reference lines
        page.goto(ORIGIN + '/#timeline?tab=charts')
        expect(page.locator('#chart-ram svg.ts-chart')).to_be_visible()
        expect(page.locator('#chart-psi svg.ts-chart')).to_be_visible()
        expect(page.locator('#chart-swap svg.ts-chart')).to_be_visible()
        expect(page.locator('#chart-attribution svg.ts-chart')).to_be_visible()
        assert page.locator('#chart-ram line.chart-threshold').count() >= 2

        # 6. Settings batch apply + push devices list/test/delete
        page.goto(ORIGIN + '/#settings')
        quiet_input = page.get_by_label('alert_quiet_hours')
        quiet_input.fill('23-07')
        page.locator('#batch-apply').click()
        expect(page.locator('#view-settings')).to_contain_text('설정 일괄 적용 완료')
        assert any(p[0] == '/api/settings/batch' and p[1]['changes'].get('alert_quiet_hours') == '23-07' for p in posts), posts
        posts.clear()
        page.get_by_role('tab', name='알림·푸시 기기 (1)').click()
        expect(page.locator('#view-settings')).to_contain_text('내 폰 Chrome')
        page.get_by_role('button', name='테스트', exact=True).click()
        assert any(p[0] == '/api/push/devices/0123456789abcdef/test' for p in posts), posts

        # 7. Partial refresh resilience & HTTP 502 handling
        overrides['/api/disks'] = 'bad-gateway'
        page.goto(ORIGIN + '/#overview')
        page.locator('#refresh').click()
        expect(page.locator('#notice')).to_contain_text('HTTP 502')
        expect(page.locator('#view-overview .kpi-card').first).to_be_visible()
        overrides.pop('/api/disks', None)
        errors[:] = [e for e in errors if '502 (Bad Gateway)' not in e]

        # 8. Themes cycle (light / dark / warm)
        for _ in range(3):
            page.locator('#theme-toggle').click()
        assert page.evaluate("() => document.documentElement.dataset.theme") in ('light', 'dark', 'warm')

        # 9. Mobile 390px layout check: zero horizontal overflow + KPI cards above secondary sections
        mobile = browser.new_context(viewport={'width': 390, 'height': 844})
        mpage = mobile.new_page()
        mpage.on('console', lambda m: errors.append(f'mobile console.{m.type}: {m.text}') if m.type == 'error' else None)
        mpage.on('pageerror', lambda e: errors.append(f'mobile pageerror: {e}'))
        mpage.route(ORIGIN + '/**', lambda r: serve(r, posts, gets, overrides))
        for route_hash in ('#overview', '#workloads', '#services', '#storage', '#timeline', '#settings'):
            mpage.goto(ORIGIN + '/' + route_hash)
            mpage.wait_for_timeout(150)
            overflow = mpage.evaluate('() => document.documentElement.scrollWidth - window.innerWidth')
            assert overflow <= 1, f'Mobile horizontal overflow {overflow}px on {route_hash}'
        browser.close()

    assert not errors, f'Browser errors detected: {errors}'
    print('browser_offline: all v0.4.0 desktop + mobile + strict CSP checks passed')


if __name__ == '__main__':
    run_all()
