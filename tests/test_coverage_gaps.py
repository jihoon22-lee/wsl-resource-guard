"""Targeted tests closing coverage gaps across services, identity, owner_worker, cli, webapp, and service_control."""
from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from wsl_resource_guard import cli, identity, owner_worker, services
from wsl_resource_guard.config import Settings
from wsl_resource_guard.processes import ProcessInfo, ProcessSnapshot, SessionUsage
from wsl_resource_guard.service_control import ControlError, ControlHandler, Controller


def _proc(pid: int, ppid: int = 1, name: str = 'python3', command: str = 'python3 app.py',
          rss: int = 100000, uid: int = 1000, cgroup: str = '/user.slice/session.scope',
          cwd: str = '/home/owner/projects/demo', argv: tuple[str, ...] = ()) -> ProcessInfo:
    return ProcessInfo(
        pid=pid, ppid=ppid, uid=uid, name=name, state='S',
        rss_kib=rss, swap_kib=0, age_seconds=3600, cwd=cwd, cgroup=cgroup,
        command=command, cpu_jiffies=10, start_ticks=12345 + pid, argv=argv or tuple(command.split()),
    )


class ServicesClientTests(unittest.TestCase):
    def test_request_control_errors_and_success(self) -> None:
        with self.assertRaises(services.ServiceUnavailable):
            services.request_control({'op': 'summary'}, socket_path='/nonexistent/wrg-missing.sock')

        # Spin up a tiny real Unix domain socket server to exercise sync & async IPC cleanly.
        with tempfile.TemporaryDirectory() as td:
            sock_path = str(Path(td) / 'ctrl.sock')
            replies = [
                json.dumps({'ok': True, 'data': {'severity': 'normal'}}).encode() + b'\n',
                json.dumps({'ok': False, 'error': 'busy', 'code': 'config_pending'}).encode() + b'\n',
                b'not-json\n',
                json.dumps({'ok': True, 'data': {'async': True}}).encode() + b'\n',
            ]
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(sock_path)
            srv.listen(4)

            def serve_all():
                for rep in replies:
                    conn, _ = srv.accept()
                    with conn:
                        conn.recv(4096)
                        conn.sendall(rep)
                srv.close()

            th = threading.Thread(target=serve_all, daemon=True)
            th.start()

            self.assertEqual(services.request_control({'op': 'summary'}, socket_path=sock_path), {'severity': 'normal'})
            with self.assertRaises(services.ServiceError) as err:
                services.request_control({'op': 'config-change'}, socket_path=sock_path)
            self.assertEqual(err.exception.code, 'config_pending')
            with self.assertRaises(services.ServiceUnavailable):
                services.request_control({'op': 'summary'}, socket_path=sock_path)
            async_res = asyncio.run(services.async_request_control({'op': 'summary'}, socket_path=sock_path))
            self.assertEqual(async_res, {'async': True})
            th.join(timeout=2)


class IdentityCoverageTests(unittest.TestCase):
    def test_describe_target_session_and_shared_runtime_and_mcp(self) -> None:
        root = _proc(100, name='claude', command='claude --project demo', rss=500000)
        child = _proc(101, ppid=100, name='node', command='node @modelcontextprotocol/server-fs', rss=200000)
        shared_root = _proc(200, name='codex', command='codex -c model=o3 app-server', rss=400000,
                            argv=('codex', '-c', 'model=o3', 'app-server'))
        procs = {100: root, 101: child, 200: shared_root}
        sess1 = SessionUsage(root_pid=100, provider='claude', root_name='claude', project='demo',
                             age_seconds=120, rss_kib=700000, process_count=2, mcp_count=1)
        sess2 = SessionUsage(root_pid=200, provider='codex', root_name='codex', project='demo',
                             age_seconds=500, rss_kib=400000, process_count=1, persistent=True)
        snap = ProcessSnapshot(
            processes=procs, sessions=[sess1, sess2], project_usage=[],
            root_for_pid={100: 100, 101: 100, 200: 200},
            provider_for_root={100: 'claude', 200: 'codex'},
        )
        d1 = identity.describe_target(snap, 100)
        self.assertTrue(d1['killable'])
        self.assertEqual(d1['kind'], 'agent_process')
        self.assertIn('claude', d1['member_names'])
        d2 = identity.describe_target(snap, 200)
        self.assertFalse(d2['killable'])
        self.assertEqual(d2['kind'], 'shared_runtime')
        self.assertTrue(identity.tool_label([child]))
        with self.assertRaises(ValueError):
            identity.describe_target(snap, 999999)

    def test_task_metadata_handles_missing_index_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            res = identity.task_metadata(Path(td), [os.getpid(), 99999999])
            self.assertIsInstance(res, dict)


class SecurityAndHandlerTests(unittest.TestCase):
    def test_control_handler_masks_oserror_and_timeout(self) -> None:
        for exc, expected_sub in (
            (OSError('/secret/internal/path permission denied'), '관리자 서비스 로그'),
            (subprocess.TimeoutExpired(['docker', 'inspect', '--secret'], 15), '시간이 초과'),
            (ValueError('internal stack detail'), '관리자 서비스 로그'),
        ):
            handler = object.__new__(ControlHandler)
            handler.request = Mock()
            handler.request.getsockopt.return_value = struct.pack('3i', 1, 1000, 1000)
            handler.server = SimpleNamespace(
                allowed_uids={1000}, web_uid=1000,
                controller=Mock(dispatch=Mock(side_effect=exc)),
            )
            handler.rfile = io.BytesIO(b'{"op":"summary"}\n')
            handler.wfile = io.BytesIO()
            handler.handle()
            reply = json.loads(handler.wfile.getvalue())
            self.assertFalse(reply['ok'])
            self.assertIn(expected_sub, reply['error'])
            self.assertNotIn('/secret/internal/path', reply['error'])
            self.assertNotIn('--secret', reply['error'])

    def test_wake_guard_uses_verified_sighup_with_owner_uid(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reg = root / 'registry.json'
            reg.write_text(json.dumps({'version': 1, 'owner': 'owner', 'origin': 'https://pc.example', 'services': []}))
            ctrl = Controller(registry=reg, shared=root / 'shared')
            with (patch('wsl_resource_guard.service_control.pwd.getpwnam', return_value=SimpleNamespace(pw_uid=1000, pw_gid=1000)),
                  patch.object(ctrl, '_owner_context', return_value={'state': {'writer_pid': 4321, 'writer_start_ticks': 999}}),
                  patch('wsl_resource_guard.processes.signal_verified_sighup', return_value=True) as sig):
                ctrl._wake_guard()
            sig.assert_called_once_with(4321, 999, 1000)

    def test_webapp_sliding_session_and_support_bundle_and_hashed_cache(self) -> None:
        from starlette.testclient import TestClient
        from wsl_resource_guard.web_server import _UnixTransportASGI
        from wsl_resource_guard.webapp import SESSION_COOKIE_NAME, _sign_session, create_app

        origin = 'https://pc.example.ts.net:9443'
        secret = 'test-secret-key'
        ctrl = Mock(return_value={'schema': 1, 'redacted': True})
        app = create_app({'origin': origin, 'allowed_logins': ['owner@example.com'], 'secret_key': secret}, ctrl)
        client = TestClient(_UnixTransportASGI(app), base_url=origin)
        headers = {'Tailscale-User-Login': 'owner@example.com'}

        # Seed a valid session cookie with < 30 min remaining -> should slide without rotating CSRF!
        near_exp_sess = {'login': 'owner@example.com', 'csrf': 'keep-this-csrf', 'exp': int(time.time()) + 600}
        cookie_val = _sign_session(secret.encode(), near_exp_sess)
        res = client.get('/api/bootstrap', headers=headers, cookies={SESSION_COOKIE_NAME: cookie_val})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['csrf'], 'keep-this-csrf')
        self.assertIn(SESSION_COOKIE_NAME, res.headers.get('set-cookie', ''))

        # Support bundle returns attachment header
        b = client.get('/api/support-bundle', headers=headers)
        self.assertEqual(b.status_code, 200)
        self.assertIn('attachment', b.headers.get('content-disposition', ''))
        ctrl.assert_called_with({'op': 'support-bundle'})

        # Unexpected exception in SSE stream is masked (never leaks raw exception text)
        ctrl.side_effect = RuntimeError('SECRET_DB_PATH_LEAK')
        app_stream = create_app(
            {'origin': origin, 'allowed_logins': ['owner@example.com'], 'secret_key': secret},
            ctrl, sleep=lambda _s: None, stream_seconds=0.001,
        )
        sc = TestClient(_UnixTransportASGI(app_stream), base_url=origin)
        sr = sc.get('/api/stream?metrics=1', headers=headers)
        self.assertEqual(sr.status_code, 200)
        self.assertNotIn('SECRET_DB_PATH_LEAK', sr.text)

    def test_cli_support_bundle_writes_0600_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_file = Path(td) / 'bundle.json'
            cfg_file = Path(td) / 'config.toml'
            cfg_file.write_text(f'state_dir = "{td}"\n')
            with patch.object(cli, 'request_control', side_effect=services.ServiceUnavailable('down')):
                rc = cli.main(['--config', str(cfg_file), 'support-bundle', '--output', str(out_file)])
            self.assertEqual(rc, 0)
            self.assertTrue(out_file.is_file())
            self.assertEqual(out_file.stat().st_mode & 0o777, 0o600)
            data = json.loads(out_file.read_text())
            self.assertTrue(data['redacted'])

    def test_owner_worker_weekly_status_and_dispatch_errors(self) -> None:
        self.assertEqual(owner_worker.weekly_status('bad'), {})
        ws = owner_worker.weekly_status({'slot': '2026-W50', 'sent_at': 123.0, 'results': {'gmail': 'ok', 'evil': 'drop'}})
        self.assertEqual(ws['results'], {'gmail': 'ok'})
        with self.assertRaises(ValueError):
            owner_worker.dispatch('unknown-op', {})
        with self.assertRaises(ValueError):
            owner_worker.dispatch('paseo-health', {'path': '/etc/passwd'})


if __name__ == '__main__':
    unittest.main()
