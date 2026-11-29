"""M2 unit tests: batch config, service update, container/since logs, push devices,
SIGKILL escalation, and target-detail children."""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import tempfile
import time
import unittest
from unittest.mock import patch

from wsl_resource_guard.actions import Actions
from wsl_resource_guard.config import Settings, is_web_editable, write_config_batch
from wsl_resource_guard.controller_helpers import push_device_id
from wsl_resource_guard.daemon import apply_config_request
from wsl_resource_guard.processes import ProcessInfo, ProcessSnapshot, SessionUsage
from wsl_resource_guard.service_control import ControlError, Controller, atomic_json


def _make_controller(tmp: Path, run=None, services=None):
    registry = tmp / 'registry.json'
    shared = tmp / 'shared'
    shared.mkdir(parents=True, exist_ok=True)
    atomic_json(registry, {
        'version': 1,
        'owner': os.environ.get('USER', 'user'),
        'origin': 'https://example.ts.net',
        'services': services if services is not None else [
            {'id': 'demo-web', 'key': 'systemd:demo-web.service', 'kind': 'systemd',
             'target': 'demo-web.service', 'name': 'Demo Web', 'category': 'app',
             'notice': '', 'owned': False, 'autostart': True, 'url': 'https://example.ts.net:8080'},
            {'id': 'compose-stack', 'key': 'compose:stack', 'kind': 'compose',
             'target': 'stack', 'name': 'Stack', 'category': 'app',
             'notice': '', 'owned': False, 'autostart': True, 'url': ''},
        ],
    })
    return Controller(registry=registry, run=run or (lambda *a, **kw: ''), shared=shared)


def _dummy_owner_context(config_path: Path, state_dir: Path):
    settings = Settings(config_path=config_path, state_dir=str(state_dir))
    return {
        'settings': {
            **{f: getattr(settings, f) for f in settings.__dataclass_fields__
               if f not in ('load_warnings', 'config_path', 'secrets_path')},
            'config_path': str(config_path),
            'secrets_path': str(state_dir / 'secrets.json'),
        },
        'state': {'updated_at': time.time(), 'severity': 'normal'},
        'channels': {},
    }


class ConfigBatchTests(unittest.TestCase):
    def test_is_web_editable_boundaries(self) -> None:
        self.assertTrue(is_web_editable('warning_available_gib'))
        self.assertTrue(is_web_editable('alert_quiet_hours'))
        self.assertTrue(is_web_editable('weekly_report_enabled'))
        self.assertTrue(is_web_editable('weekly_report_weekday'))
        self.assertTrue(is_web_editable('weekly_report_hour'))
        # Notification channel switches must stay terminal-only.
        for key in ('gmail_enabled', 'discord_enabled', 'webhook_enabled', 'push_enabled', 'windows_toast_enabled'):
            self.assertFalse(is_web_editable(key), key)

    def test_write_config_batch_updates_keys_and_disk_tables(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / 'config.toml'
            cfg.write_text('# comment\nwarning_available_gib = 4.0\n\n[disk_thresholds.C]\nwarning_free_percent = 15\n')
            write_config_batch(
                cfg,
                {'warning_available_gib': 5.0, 'critical_available_gib': 2.5, 'alert_quiet_hours': '23-07'},
                {'E': {'warning_free_percent': 8.0, 'critical_free_percent': 4.0}},
            )
            loaded = Settings.load(cfg)
            self.assertEqual(loaded.warning_available_gib, 5.0)
            self.assertEqual(loaded.critical_available_gib, 2.5)
            self.assertEqual(loaded.alert_quiet_hours, '23-07')
            self.assertEqual(loaded.disk_thresholds['C']['warning_free_percent'], 15)
            self.assertEqual(loaded.disk_thresholds['E']['warning_free_percent'], 8.0)

            # Reset E override with empty dict.
            write_config_batch(cfg, {}, {'E': {}})
            loaded2 = Settings.load(cfg)
            self.assertNotIn('E', loaded2.disk_thresholds)
            self.assertIn('C', loaded2.disk_thresholds)

    def test_controller_and_daemon_apply_batch_and_enforce_security(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / 'config.toml'
            cfg.write_text('warning_available_gib = 4.0\ncritical_available_gib = 2.0\n')
            state_dir = root / 'state'
            state_dir.mkdir()
            ctrl = _make_controller(root)
            ctx = _dummy_owner_context(cfg, state_dir)

            with (patch.object(ctrl, '_owner_context', return_value=ctx),
                  patch.object(ctrl, '_owner_read', return_value={}),
                  patch.object(ctrl, '_wake_guard') as wake):
                # Forbidden channel toggle must be rejected.
                with self.assertRaises(ControlError):
                    ctrl.request_config_batch({'gmail_enabled': False}, actor='alice')
                # Disabling host alerts via 0 must be rejected.
                with self.assertRaises(ControlError):
                    ctrl.request_config_batch({'warning_host_available_gib': 0}, actor='alice')
                # Coordinated warning + critical shift succeeds in one batch!
                res = ctrl.request_config_batch(
                    {'warning_available_gib': 1.5, 'critical_available_gib': 1.0,
                     'alert_quiet_hours': '23:30-07:00', 'weekly_report_enabled': False},
                    {'E': {'warning_free_percent': 12.0, 'critical_free_percent': 5.0}},
                    actor='alice',
                )
                self.assertIn('id', res)
                wake.assert_called_once()

            settings = Settings(config_path=cfg, state_dir=str(state_dir))
            applied = apply_config_request(settings, shared_dir=ctrl.shared)
            self.assertIsNotNone(applied)
            self.assertTrue(applied['ok'], applied)
            reloaded = Settings.load(cfg)
            self.assertEqual(reloaded.warning_available_gib, 1.5)
            self.assertEqual(reloaded.critical_available_gib, 1.0)
            self.assertEqual(reloaded.alert_quiet_hours, '23:30-07:00')
            self.assertFalse(reloaded.weekly_report_enabled)
            self.assertEqual(reloaded.disk_thresholds['E']['warning_free_percent'], 12.0)


class ServiceUpdateAndLogsTests(unittest.TestCase):
    def test_service_update_name_and_url_clears_health(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl = _make_controller(Path(tmp))
            ctrl._health['demo-web'] = {'ok': True, 'url': 'https://example.ts.net:8080'}
            res = ctrl.update_service('demo-web', name='Renamed Demo', url='https://example.ts.net:9090')
            self.assertEqual(res['name'], 'Renamed Demo')
            self.assertEqual(res['url'], 'https://example.ts.net:9090')
            self.assertNotIn('demo-web', ctrl._health)
            # Clear URL with empty string.
            res2 = ctrl.update_service('demo-web', url='')
            self.assertEqual(res2['url'], '')
            # Reject invalid inputs.
            with self.assertRaises(ControlError):
                ctrl.update_service('demo-web', url='javascript:alert(1)')
            with self.assertRaises(ControlError):
                ctrl.update_service('demo-web', url='https://user:pass@example.ts.net')
            with self.assertRaises(ControlError):
                ctrl.update_service('missing-id', name='X')

    def test_logs_container_filter_and_since_validation(self) -> None:
        calls: list[tuple[str, ...]] = []
        cid1 = 'a' * 64
        cid2 = 'b' * 64

        def fake_run(*args, **kwargs):
            calls.append(args)
            if args[:2] == ('systemctl', 'show'):
                return 'ActiveState=active'
            if args[:2] == ('docker', 'ps'):
                return f'{cid1}\n{cid2}'
            if args[:2] == ('docker', 'inspect'):
                return (
                    f'"{cid1}"\t"/stack-api-1"\t{{"Status":"running"}}\t{{"Name":"unless-stopped"}}\t{{"com.docker.compose.project":"stack"}}\n'
                    f'"{cid2}"\t"/stack-db-1"\t{{"Status":"running"}}\t{{"Name":"unless-stopped"}}\t{{"com.docker.compose.project":"stack"}}'
                )
            if args[:2] == ('docker', 'logs'):
                return f'log-for-{args[-1][:4]}'
            if args[0] == 'journalctl':
                return 'journal-line'
            return ''

        with tempfile.TemporaryDirectory() as tmp:
            ctrl = _make_controller(Path(tmp), run=fake_run)
            res = ctrl.logs('compose-stack', lines=50, container='stack-api-1', since='2026-11-30T00:00:00Z')
            self.assertEqual(res['containers'], ['stack-api-1', 'stack-db-1'])
            self.assertIn('log-for-aaaa', res['text'])
            self.assertNotIn('log-for-bbbb', res['text'])
            # Reject unknown container name.
            with self.assertRaises(ControlError):
                ctrl.logs('compose-stack', container='--evil')
            # Reject flag injection in since.
            with self.assertRaises(ControlError):
                ctrl.logs('demo-web', since='--follow')
            # Valid since on systemd passes --since=...
            jres = ctrl.logs('demo-web', lines=20, since='2026-11-30T00:00:00Z')
            self.assertEqual(jres['text'], 'journal-line')
            self.assertTrue(any('--since=2026-11-30T00:00:00Z' in c for c in calls if c[0] == 'journalctl'))


class PushDeviceTests(unittest.TestCase):
    def test_push_devices_hide_endpoints_and_support_delete_and_test(self) -> None:
        from wsl_resource_guard import webpush
        with tempfile.TemporaryDirectory() as tmp:
            ctrl = _make_controller(Path(tmp))
            ep1 = 'https://fcm.googleapis.com/fcm/send/secret-token-1'
            ep2 = 'https://updates.push.services.mozilla.com/wpush/v2/secret-token-2'
            subs = [
                {'endpoint': ep1, 'keys': {'p256dh': 'k1', 'auth': 'a1'}, 'label': 'Pixel', 'created_at': 100.0},
                {'endpoint': ep2, 'keys': {'p256dh': 'k2', 'auth': 'a2'}, 'label': 'Laptop', 'created_at': 200.0},
            ]
            (ctrl.shared / webpush.SUBSCRIPTIONS_FILE).write_text(json.dumps(subs))
            (ctrl.shared / webpush.VAPID_FILE).write_text(json.dumps({'private_key': 'priv', 'public_key': 'pub'}))

            with patch.object(ctrl, '_owner_read', return_value=[]):
                listed = ctrl.push_devices()['devices']
                self.assertEqual(len(listed), 2)
                serialized = json.dumps(listed)
                self.assertNotIn('secret-token-1', serialized)
                self.assertNotIn('p256dh', serialized)
                self.assertEqual(listed[0]['id'], push_device_id(ep1))
                self.assertEqual(listed[0]['host'], 'fcm.googleapis.com')

                with (patch.object(webpush, 'validate_subscription', side_effect=lambda s: s),
                      patch.object(webpush, 'send', return_value=(True, 'HTTP 201', False))):
                    tested = ctrl.push_test_device(push_device_id(ep1))
                    self.assertIn('Pixel', tested['message'])

                deleted = ctrl.push_delete_device(push_device_id(ep1))
                self.assertEqual(deleted['subscriptions'], 1)
                self.assertEqual(len(ctrl.push_devices()['devices']), 1)

                with self.assertRaises(ControlError):
                    ctrl.push_delete_device('not-a-valid-hex-id!')


class ActionEscalateAndTargetDetailTests(unittest.TestCase):
    def _snapshot(self, pid=5000, start_ticks=999, uid=1000, child_pid=5001, child_ticks=1000):
        root = ProcessInfo(pid=pid, ppid=1, uid=uid, name='codex', command='codex chat',
                           argv=('codex', 'chat'), cwd='/tmp', rss_kib=400000, swap_kib=0,
                           age_seconds=100.0, state='S', start_ticks=start_ticks, cgroup='')
        child = ProcessInfo(pid=child_pid, ppid=pid, uid=uid, name='node', command='node worker.js',
                            argv=('node', 'worker.js'), cwd='/tmp', rss_kib=800000, swap_kib=1024,
                            age_seconds=90.0, state='S', start_ticks=child_ticks, cgroup='')
        session = SessionUsage(provider='codex', project='demo', root_pid=pid, root_name='codex',
                               rss_kib=1200000, swap_kib=1024, process_count=2, age_seconds=100.0)
        return ProcessSnapshot(
            processes={pid: root, child_pid: child},
            sessions=[session],
            project_usage=[],
            root_for_pid={pid: pid, child_pid: pid},
            provider_for_root={pid: 'codex'},
            mcp_groups=[],
        )

    def test_escalate_sends_sigkill_only_to_verified_remaining_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            actions = Actions(Path(tmp) / 'actions.json')
            snap = self._snapshot()
            with patch('wsl_resource_guard.identity.boot_id', return_value='boot-1'), \
                 patch('wsl_resource_guard.actions.boot_id', return_value='boot-1'):
                preview = actions.preview(snap, 5000, {}, 'alice')
                with patch('wsl_resource_guard.processes.signal_verified_process', return_value=True):
                    executed = actions.execute(preview['id'], snap, {}, 'alice', 1000)
                self.assertEqual(executed['status'], 'verifying')
                # Both processes still alive -> status becomes remaining.
                st = actions.status(preview['id'], snap, 'alice')
                self.assertEqual(st['status'], 'remaining')
                self.assertEqual(sorted(st['remaining']), [5000, 5001])

                sent: list[tuple[int, int]] = []
                def fake_signal(proc, uid, sig):
                    sent.append((proc.pid, sig))
                    return True

                with patch('wsl_resource_guard.processes.signal_verified_process', side_effect=fake_signal):
                    esc = actions.escalate(preview['id'], snap, 'alice', 1000)
                    self.assertEqual(esc['status'], 'verifying')
                    self.assertEqual(sorted(esc['escalated_pids']), [5000, 5001])
                    self.assertTrue(all(sig == signal.SIGKILL for _, sig in sent))
                    # Second call is idempotent and sends no further signals.
                    sent.clear()
                    esc2 = actions.escalate(preview['id'], snap, 'alice', 1000)
                    self.assertEqual(sent, [])
                    self.assertEqual(esc2['id'], esc['id'])

    def test_dispatch_requires_confirm_for_action_escalate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl = _make_controller(Path(tmp))
            with self.assertRaises(ControlError):
                ctrl.dispatch({'op': 'action-escalate', 'id': 'a' * 32, 'actor': 'alice'}, uid=1000, web_uid=999)

    def test_target_detail_includes_sorted_children(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl = _make_controller(Path(tmp))
            snap = self._snapshot()
            with (patch.object(ctrl, '_action_snapshot', return_value=(snap, 5000, {}, None)),
                  patch('wsl_resource_guard.identity.boot_id', return_value='boot-1')):
                detail = ctrl.target_detail('a' * 32)
            self.assertEqual([c['pid'] for c in detail['children']], [5001, 5000])
            self.assertEqual(detail['children'][0]['name'], 'node')


if __name__ == '__main__':
    unittest.main()
