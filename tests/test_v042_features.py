"""Unit tests for v0.4.2 new features and security/contract fixes."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from wsl_resource_guard.config import (
    Settings,
    allowed_channels_for_severity,
    coerce_config_value,
    parse_channel_routing,
    parse_config_value,
)
from wsl_resource_guard.daemon import evaluate, read_service_leaks
from wsl_resource_guard.delivery import Delivery, read_json_safe
from wsl_resource_guard.incidents import incident_message, reconcile
from wsl_resource_guard.metrics import SystemMetrics
from wsl_resource_guard.notifications import NotificationResult
from wsl_resource_guard.processes import ProcessSnapshot
from wsl_resource_guard.support_bundle import build_support_bundle


def _base_metrics(now: float = 1700001000.0) -> SystemMetrics:
    return SystemMetrics(
        timestamp=now,
        mem_total_kib=16 * 1024 * 1024,
        mem_available_kib=10 * 1024 * 1024,
        swap_total_kib=4 * 1024 * 1024,
        swap_free_kib=4 * 1024 * 1024,
        psi_some_avg60=0.0,
        psi_full_avg60=0.0,
        psi_status='normal',
        pswpout_pages=0,
        oom_kills=0,
        swap_out_mib_per_minute=0.0,
        pswpin_pages=0,
        swap_in_mib_per_minute=0.0,
    )


def _empty_snapshot() -> ProcessSnapshot:
    return ProcessSnapshot(processes={}, sessions=[], project_usage=[], root_for_pid={}, provider_for_root={})


class ChannelRoutingTests(unittest.TestCase):
    def test_parse_and_validate_routing(self) -> None:
        self.assertEqual(parse_channel_routing(''), '')
        self.assertEqual(parse_channel_routing('push, toast, discord, push'), 'push,windows_toast,discord')
        self.assertEqual(parse_config_value('alert_routing_warning', 'push,discord'), 'push,discord')
        self.assertEqual(coerce_config_value('alert_routing_critical', 'gmail,toast'), 'gmail,windows_toast')
        with self.assertRaises(ValueError):
            parse_channel_routing('push,slack_invalid')

    def test_delivery_respects_severity_routing_and_keeps_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / 'state'
            shared = root / 'shared'
            state_dir.mkdir()
            shared.mkdir()
            now = 1700001000.0
            settings = Settings(
                state_dir=str(state_dir),
                windows_toast_enabled=True,
                gmail_enabled=True,
                discord_enabled=True,
                alert_routing_warning='discord',
                alert_routing_critical='gmail,windows_toast',
            )
            self.assertEqual(allowed_channels_for_severity(settings, 'warning'), {'discord'})
            self.assertEqual(allowed_channels_for_severity(settings, 'critical'), {'gmail', 'windows_toast'})
            # Seed one warning incident and one critical incident.
            inc_store = {
                'version': 1,
                'updated_at': now,
                'incidents': [
                    {
                        'id': 'a' * 32, 'key': 'available_ram:b1', 'state': 'active', 'severity': 'warning',
                        'revision': 1, 'opened_at': now - 30, 'observed_at': now, 'reason': '가용 RAM 3.5 GiB',
                        'transitions': [], 'targets': [],
                    },
                    {
                        'id': 'b' * 32, 'key': 'oom_kill:b1', 'state': 'active', 'severity': 'critical',
                        'revision': 1, 'opened_at': now - 20, 'observed_at': now, 'reason': 'OOM kill 1건',
                        'transitions': [], 'targets': [],
                    },
                ],
            }
            (state_dir / 'incidents.json').write_text(json.dumps(inc_store))
            sent: list[tuple[str, str]] = []

            def fake_send(dest, row, _notifier, _origin):
                sent.append((row['severity'], dest['channel']))
                return NotificationResult(dest['channel'], True, 'ok')

            delivery = Delivery(settings, shared, clock=lambda: now)
            with patch.object(Settings, 'load_secrets', return_value={
                'gmail_user': 'u@example.com', 'gmail_app_password': 'pw', 'gmail_to': 'to@example.com',
                'discord_webhook_url': 'https://discord.com/api/webhooks/1/x',
            }):
                count = delivery.tick(send=fake_send, max_sends=10)
            self.assertEqual(count, 3)
            self.assertEqual(sorted(sent), [('critical', 'gmail'), ('critical', 'windows_toast'), ('warning', 'discord')])


class ServiceLeakIncidentTests(unittest.TestCase):
    def test_service_leaks_become_warning_incidents(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            shared = Path(tmp)
            now = 1700001000.0
            (shared / 'service-leaks.json').write_text(json.dumps({
                'updated_at': now - 30,
                'leaks': [{'id': 'opencode-web', 'name': 'OpenCode Web',
                           'from_bytes': 1 * 2**30, 'to_bytes': 2 * 2**30, 'hours': 6.0}],
            }))
            leaks = read_service_leaks(shared, now=now)
            self.assertEqual(len(leaks), 1)
            # Stale leak file (>15 min) is ignored.
            self.assertEqual(read_service_leaks(shared, now=now + 2000), [])

            metrics = _base_metrics(now)
            snap = _empty_snapshot()
            settings = Settings()
            ev = evaluate(metrics, snap, settings, service_leaks=leaks)
            self.assertEqual(ev.severity, 'warning')
            self.assertTrue(any(c['key'] == 'warning.service_leak.opencode-web' for c in ev.conditions))

            store = reconcile({'version': 1, 'updated_at': 0, 'incidents': []}, ev.conditions, snap, metrics, settings, boot='b1')
            self.assertEqual(len(store['incidents']), 1)
            row = store['incidents'][0]
            self.assertIn('서비스 화면에서', row['guidance'])
            title, plain, _ = incident_message(row, 'https://pc.example.ts.net:9443')
            self.assertIn('서비스 메모리 누수 의심', title)
            self.assertIn('opencode-web', title)
            self.assertIn('/#incident?id=' + row['id'], plain)


class SupportBundleAndCorruptionTests(unittest.TestCase):
    def test_support_bundle_redacts_secrets_and_paths(self) -> None:
        bundle = build_support_bundle(
            settings_info={
                'config_path': '/home/secretuser/.config/config.toml',
                'load_warnings': [],
                'disk_drives': ['C'],
                'disk_thresholds': {},
                'channels': {'gmail': 'configured'},
                'channel_errors': {},
                'rules': [{'key': 'warning_available_gib', 'value': 4.0}],
            },
            state={
                'version': 1,
                'updated_at': 1700001000.0,
                'severity': 'normal',
                'reasons': [],
                'sessions': [{'root_pid': 10, 'command': 'secret --token=xyz'}],
                'metrics': {
                    'mem_available_kib': 8000000,
                    'host': {
                        'schema': 1, 'status': 'ok', 'source': 'windows-agent',
                        'processes': [{'name': 'SecretApp', 'working_set_bytes': 123}],
                        'vhd_path': '/mnt/c/Users/Alice/ext4.vhdx',
                    },
                    'disks': [{'id': 'C:', 'mount': '/mnt/c', 'vhd': {'path': '/mnt/c/ext4.vhdx', 'file_bytes': 100}}],
                },
            },
            incidents=[],
            services=[{'id': 'demo', 'state': 'active', 'url': 'https://secret.ts.net'}],
            audit=[{'time': '2026-12-15T00:00:00Z', 'actor': 'alice@example.com', 'op': 'action', 'ok': True}],
        )
        dumped = json.dumps(bundle)
        self.assertTrue(bundle['redacted'])
        self.assertNotIn('SecretApp', dumped)
        self.assertNotIn('secretuser', dumped)
        self.assertNotIn('ext4.vhdx', dumped)
        self.assertNotIn('--token=xyz', dumped)
        self.assertNotIn('alice@example.com', dumped)
        self.assertNotIn('secret.ts.net', dumped)

    def test_delivery_quarantines_corrupt_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad = root / 'delivery.json'
            bad.write_text('{corrupt json', encoding='utf-8')
            result = read_json_safe(bad, {'version': 1, 'events': {}}, now=1700001000.0, quarantine=True)
            self.assertEqual(result, {'version': 1, 'events': {}})
            self.assertFalse(bad.exists())
            self.assertEqual(len(list(root.glob('delivery.damaged-*.json'))), 1)


if __name__ == '__main__':
    unittest.main()
