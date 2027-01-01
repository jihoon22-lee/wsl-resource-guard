import unittest
import json
from unittest.mock import Mock

try:
    from starlette.testclient import TestClient
    from wsl_resource_guard.web_server import _UnixTransportASGI
    from wsl_resource_guard.webapp import create_app
except ImportError:
    create_app = None


@unittest.skipIf(create_app is None, 'Run uv sync --locked --extra web --group dev to test the dashboard')
class WebTests(unittest.TestCase):
    def setUp(self):
        self.control = Mock(return_value={'services': [], 'origin': 'https://pc.example.ts.net:9443'})
        self.origin = 'https://pc.example.ts.net:9443'
        self.app = create_app(
            {'origin': self.origin, 'allowed_logins': ['owner@example.com'],
             'secret_key': 'test-only-not-a-production-key'},
            self.control,
        )
        self.client = TestClient(_UnixTransportASGI(self.app), base_url=self.origin)
        self.tcp_client = TestClient(self.app, base_url=self.origin)
        self.headers = {'Tailscale-User-Login': 'owner@example.com'}

    def get(self, path, headers=None, tcp=False):
        client = self.tcp_client if tcp else self.client
        return client.get(path, headers=self.headers if headers is None else headers)

    def token(self):
        return self.get('/api/bootstrap').json()['csrf']

    def test_history_detail_is_fixed_read_only_and_bounded(self):
        url = '/api/history/detail'
        self.assertEqual(self.get(url + '?at=123.5', headers={}).status_code, 403)
        for query in ('', '?at=nan', '?start=2&end=1', '?start=1&end=1300000',
                      '?at=1&at=2', '?at=1&target=foo', '?at=1&start=1&end=2'):
            self.assertEqual(self.get(url + query).status_code, 400)
        self.control.assert_not_called()
        self.assertEqual(self.get(url + '?at=123.5').status_code, 200)
        self.control.assert_called_once_with({'op': 'history-detail', 'at': 123.5})
        self.assertEqual(self.get(url + '?start=1&end=60').status_code, 200)
        self.control.assert_called_with({'op': 'history-detail', 'start': 1, 'end': 60})

    def test_missing_identity_is_denied(self):
        self.assertEqual(self.get('/api/services', headers={}).status_code, 403)
        self.control.assert_not_called()

    def test_other_tailnet_user_is_denied(self):
        self.assertEqual(self.get('/api/services', headers={'Tailscale-User-Login': 'other@example.com'}).status_code, 403)
        self.control.assert_not_called()

    def test_direct_tcp_requests_cannot_spoof_headers(self):
        self.assertEqual(self.get('/api/services', tcp=True).status_code, 403)
        self.control.assert_not_called()

    def test_serve_unix_proxy_localhost_host_is_supported(self):
        localhost_client = TestClient(_UnixTransportASGI(self.app), base_url='https://localhost')
        result = localhost_client.get('/api/services', headers=self.headers)
        self.assertEqual(result.status_code, 200)

    def test_wrong_host_is_denied(self):
        evil_client = TestClient(_UnixTransportASGI(self.app), base_url='https://evil.example')
        result = evil_client.get('/api/services', headers=self.headers)
        self.assertEqual(result.status_code, 403)

    def test_missing_csrf_is_denied(self):
        result = self.client.post(
            '/api/services/compose-demo/action',
            headers={**self.headers, 'Origin': self.origin},
            json={'action': 'stop'},
        )
        self.assertEqual(result.status_code, 403)
        self.control.assert_not_called()

    def test_wrong_origin_is_denied_even_with_csrf(self):
        token = self.token()
        result = self.client.post(
            '/api/services/demo/action',
            headers={**self.headers, 'Origin': 'https://evil.example', 'X-CSRF-Token': token},
            json={'action': 'stop'},
        )
        self.assertEqual(result.status_code, 403)
        self.control.assert_not_called()

    def test_authenticated_confirmed_action_uses_fixed_operation(self):
        token = self.token()
        result = self.client.post(
            '/api/services/demo/action',
            headers={**self.headers, 'Origin': self.origin, 'X-CSRF-Token': token},
            json={'action': 'stop', 'confirmed': True, 'op': 'shell', 'source': 'cli'},
        )
        self.assertEqual(result.status_code, 200)
        self.control.assert_called_once_with(
            {'op': 'action', 'id': 'demo', 'action': 'stop', 'confirmed': True, 'actor': 'owner@example.com'}
        )

    def test_confirmed_string_is_not_confirmation(self):
        token = self.token()
        self.client.post(
            '/api/services/demo/action',
            headers={**self.headers, 'Origin': self.origin, 'X-CSRF-Token': token},
            json={'action': 'remove', 'confirmed': 'false'},
        )
        self.assertFalse(self.control.call_args.args[0]['confirmed'])

    def test_legacy_direct_kill_routes_are_removed(self):
        token = self.token()
        headers = {**self.headers, 'Origin': self.origin, 'X-CSRF-Token': token}
        for path in ('/api/sessions/1234/kill', '/api/sessions/kill-stale'):
            res = self.client.post(path, headers=headers, json={'confirmed': True})
            self.assertEqual(res.status_code, 404)
        self.control.assert_not_called()

    def test_controller_unreachable_is_503_not_400(self):
        from wsl_resource_guard.services import ServiceError, ServiceUnavailable
        self.control.side_effect = ServiceUnavailable('socket missing')
        result = self.get('/api/services')
        self.assertEqual(result.status_code, 503)
        self.assertIn('socket missing', result.json()['error'])
        self.control.side_effect = ServiceError('등록된 서비스를 찾을 수 없습니다.')
        result = self.get('/api/services')
        self.assertEqual(result.status_code, 400)

    def test_logs_forwards_lines_container_and_since_to_controller(self):
        self.assertEqual(self.get('/api/services/demo/logs?lines=500&container=api&since=2026-11-30T00:00:00Z').status_code, 200)
        self.control.assert_called_with({
            'op': 'logs', 'id': 'demo', 'lines': 500,
            'container': 'api', 'since': '2026-11-30T00:00:00Z',
        })
        self.get('/api/services/demo/logs?lines=abc')
        self.control.assert_called_with({'op': 'logs', 'id': 'demo', 'lines': 200})

    def test_read_only_monitor_routes(self):
        for path, payload in [
            ('/api/monitor', {'op': 'monitor', 'force': False}),
            ('/api/monitor?force=1', {'op': 'monitor', 'force': True}),
            ('/api/history', {'op': 'history', 'range': '3h'}),
            ('/api/history?range=7d', {'op': 'history', 'range': '7d'}),
            ('/api/alerts', {'op': 'alerts'}),
            ('/api/settings', {'op': 'settings'}),
            ('/api/push/devices', {'op': 'push-devices'}),
        ]:
            self.assertEqual(self.get(path).status_code, 200)
            self.control.assert_called_with(payload)

    def test_disk_routes_are_authenticated_read_only(self):
        self.assertEqual(self.get('/api/disks?force=1').status_code, 200)
        self.control.assert_called_with({'op': 'disks', 'force': True})
        self.assertEqual(self.get('/api/disks', headers={}).status_code, 403)

    def test_security_headers_and_cookie(self):
        response = self.get('/api/bootstrap')
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertEqual(response.headers['X-Frame-Options'], 'DENY')
        cookie = response.headers['set-cookie']
        for value in ('Secure', 'HttpOnly', 'samesite=strict'):
            self.assertIn(value.lower(), cookie.lower())

    def test_csp_has_no_unsafe_inline(self):
        response = self.get('/')
        csp = response.headers['Content-Security-Policy']
        self.assertNotIn('unsafe-inline', csp)
        self.assertNotIn('style-src-attr', csp)

    def test_identity_is_checked_for_each_request(self):
        self.token()
        self.assertEqual(self.get('/api/services', headers={'Tailscale-User-Login': 'other@example.com'}).status_code, 403)

    def test_large_body_is_rejected(self):
        token = self.token()
        response = self.client.post(
            '/api/services/demo/action',
            headers={**self.headers, 'Origin': self.origin, 'X-CSRF-Token': token},
            json={'action': 'x' * 20000},
        )
        self.assertEqual(response.status_code, 413)

    def test_page_and_assets_require_identity(self):
        self.assertEqual(self.get('/').status_code, 200)
        self.assertEqual(self.get('/assets/icon.svg').status_code, 200)
        self.assertEqual(self.get('/assets/icon.svg', headers={}).status_code, 403)


@unittest.skipIf(create_app is None, 'Run uv sync --locked --extra web --group dev to test the dashboard')
class NewRouteTests(unittest.TestCase):
    setUp, get, token = WebTests.setUp, WebTests.get, WebTests.token

    def post(self, path, body):
        return self.client.post(
            path,
            json=body,
            headers={**self.headers, 'Origin': self.origin, 'X-CSRF-Token': self.token()},
        )

    def test_service_worker_is_served_from_root_as_javascript(self):
        result = self.get('/sw.js')
        self.assertEqual(result.status_code, 200)
        self.assertIn('javascript', result.headers['Content-Type'])
        self.assertIn('showNotification', result.text)

    def test_new_writes_validate_types_before_reaching_the_controller(self):
        for path, body in (
            ('/api/alerts/snooze', {'minutes': True}),
            ('/api/alerts/snooze', {'minutes': '60'}),
            ('/api/settings/change', {'key': 'x', 'value': True}),
            ('/api/settings/batch', {'changes': []}),
            ('/api/actions/0123456789abcdef0123456789abcdef/escalate', {'confirmed': 'true'}),
            ('/api/push/subscribe', {'subscription': 'x'}),
            ('/api/push/unsubscribe', {}),
            ('/api/push/status', {'subscription': []}),
        ):
            self.control.reset_mock()
            self.assertEqual(self.post(path, body).status_code, 400, path)
            self.control.assert_not_called()
        self.post('/api/alerts/snooze', {'minutes': 60})
        self.assertEqual(self.control.call_args.args[0]['op'], 'snooze')
        self.assertEqual(self.control.call_args.args[0]['actor'], 'owner@example.com')

    def test_v04_routes_forward_exact_operations(self):
        self.assertEqual(self.post('/api/settings/batch', {
            'changes': {'warning_available_gib': 5.0},
            'disk_thresholds': {'E': {'warning_free_percent': 10.0}},
        }).status_code, 200)
        self.control.assert_called_with({
            'op': 'config-batch',
            'changes': {'warning_available_gib': 5.0},
            'disk_thresholds': {'E': {'warning_free_percent': 10.0}},
            'actor': 'owner@example.com',
        })
        self.assertEqual(self.post('/api/services/demo/update', {'name': 'Demo 2', 'url': 'https://pc.example.ts.net:8080'}).status_code, 200)
        self.control.assert_called_with({
            'op': 'service-update', 'id': 'demo', 'name': 'Demo 2',
            'url': 'https://pc.example.ts.net:8080', 'actor': 'owner@example.com',
        })
        self.assertEqual(self.post('/api/push/devices/0123456789abcdef/delete', {}).status_code, 200)
        self.control.assert_called_with({'op': 'push-delete', 'id': '0123456789abcdef', 'actor': 'owner@example.com'})
        self.assertEqual(self.post('/api/push/devices/0123456789abcdef/test', {}).status_code, 200)
        self.control.assert_called_with({'op': 'push-test-device', 'id': '0123456789abcdef', 'actor': 'owner@example.com'})
        self.assertEqual(self.post('/api/actions/0123456789abcdef0123456789abcdef/escalate', {'confirmed': True}).status_code, 200)
        self.control.assert_called_with({
            'op': 'action-escalate', 'id': '0123456789abcdef0123456789abcdef',
            'confirmed': True, 'actor': 'owner@example.com',
        })

    def test_new_writes_require_csrf(self):
        result = self.client.post(
            '/api/push/test',
            json={},
            headers={**self.headers, 'Origin': self.origin},
        )
        self.assertEqual(result.status_code, 403)
        self.control.assert_not_called()

    def test_push_status_requires_csrf_and_relays_only_fixed_body_operation(self):
        subscription = {'endpoint': 'https://fcm.googleapis.com/fcm/send/fixture', 'keys': {}}
        token = self.token()
        for supplied in (False, True):
            self.control.reset_mock()
            headers = {**self.headers, 'Origin': self.origin}
            if supplied:
                headers['X-CSRF-Token'] = token
            result = self.client.post(
                '/api/push/status',
                headers=headers,
                json={'subscription': subscription, 'op': 'shell'},
            )
            self.assertEqual(result.status_code, 200 if supplied else 403)
            if supplied:
                self.control.assert_called_once_with({'op': 'push-status', 'subscription': subscription})
            else:
                self.control.assert_not_called()


@unittest.skipIf(create_app is None, 'Run uv sync --locked --extra web --group dev to test the dashboard')
class StreamTests(unittest.TestCase):
    def setUp(self):
        self.origin = 'https://pc.example.ts.net:9443'
        self.summaries = [{'severity': 'normal'}, {'severity': 'normal'}, {'severity': 'warning'}]
        def fake_control(req):
            if req['op'] == 'summary':
                return self.summaries.pop(0) if self.summaries else {'severity': 'warning'}
            if req['op'] == 'monitor':
                return {'severity': 'normal', 'metrics': {'mem_available_kib': 8 * 1024 * 1024}}
            if req['op'] == 'logs':
                return {'text': 'line-1\nline-2', 'containers': ['api'], 'fetched_at': 1700000000.0}
            return {}
        self.control = Mock(side_effect=fake_control)
        self.ticks = []
        self.app = create_app(
            {'origin': self.origin, 'allowed_logins': ['owner@example.com'],
             'secret_key': 'test-only-not-a-production-key'},
            self.control,
            sleep=self.ticks.append,
            stream_seconds=0.05,
        )
        self.client = TestClient(_UnixTransportASGI(self.app), base_url=self.origin)
        self.headers = {'Tailscale-User-Login': 'owner@example.com'}

    def open(self, path='/api/stream'):
        return self.client.get(path, headers=self.headers)

    def test_stream_sends_only_changes_and_supports_unlimited_reopens(self):
        result = self.open()
        self.assertIn('text/event-stream', result.headers['content-type'])
        body = result.text
        self.assertTrue(body.startswith('retry: 3000'))
        events = [line for line in body.splitlines() if line.startswith('data: ')]
        self.assertEqual(events[0], 'data: {"severity": "normal"}')
        self.assertEqual(events[1], 'data: {"severity": "warning"}')
        for _ in range(5):
            self.assertEqual(self.open().status_code, 200)

    def test_stream_with_metrics_and_logs_stream(self):
        res = self.open('/api/stream?metrics=1')
        self.assertEqual(res.status_code, 200)
        self.assertIn('event: summary', res.text)
        self.assertIn('event: metrics', res.text)

        lres = self.open('/api/services/demo/logs/stream?container=api')
        self.assertEqual(lres.status_code, 200)
        self.assertIn('event: init', lres.text)
        self.assertIn('line-1', lres.text)

    def test_head_on_stream_returns_200(self):
        self.assertEqual(self.client.head('/api/stream', headers=self.headers).status_code, 200)

    def test_stream_requires_identity(self):
        result = self.client.get('/api/stream', headers={})
        self.assertEqual(result.status_code, 403)
