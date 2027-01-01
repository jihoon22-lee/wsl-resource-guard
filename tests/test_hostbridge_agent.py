"""Unit tests for M5 Windows Go host agent integration and PowerShell fallback."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from wsl_resource_guard import hostbridge


class HostBridgeAgentTests(unittest.TestCase):
    def test_commit_source_and_private_working_set(self):
        raw = self._agent_payload(500)
        old = hostbridge.normalize(raw)
        self.assertEqual(old['memory']['commit_source'], 'estimate')
        self.assertIsNone(old['memory']['commit_peak_bytes'])
        self.assertIsNone(old['processes'][0]['private_working_set_bytes'])
        raw['memory'].update(commit_source='performance_info', commit_peak=31 * 2**30)
        raw['top'][0]['private_ws'] = 7 * 2**30
        new = hostbridge.normalize(raw)
        self.assertEqual(new['memory']['commit_source'], 'performance_info')
        self.assertEqual(new['memory']['commit_peak_bytes'], 31 * 2**30)
        self.assertEqual(new['processes'][0]['private_working_set_bytes'], 7 * 2**30)
        self.assertEqual(new['processes'][0]['working_set_bytes'], 8 * 2**30)
        self.assertEqual(new['vmmem']['private_bytes'], 6 * 2**30)
        raw['top'][0]['private_ws'] = -1
        raw['memory'].update(committed=None, commit_limit=None)
        failed = hostbridge.normalize(raw)
        self.assertIsNone(failed['processes'][0]['private_working_set_bytes'])
        self.assertIsNone(failed['memory']['commit_source'])
        self.assertIsNone(failed['memory']['commit_peak_bytes'])
        self.assertIsNotNone(failed['memory']['available_bytes'])

    def _agent_payload(self, observed_at: float) -> dict:
        return {
            'schema': 1,
            'source': 'windows-agent',
            'agent_version': '0.4.0',
            'observed_at': observed_at,
            'os': {'total_kb': 32 * 1024 * 1024, 'free_kb': 12 * 1024 * 1024, 'build': '22631', 'boot': '2026-11-30T00:00:00Z'},
            'memory': {'available': 12 * 2**30, 'committed': 20 * 2**30, 'commit_limit': 40 * 2**30},
            'pagefile': [],
            'vmmem': [{'name': 'vmmemWSL', 'ws': 8 * 2**30, 'private': 6 * 2**30}],
            'top': [{'name': 'vmmemWSL', 'ws': 8 * 2**30}],
            'volumes': [{'id': 'C:', 'total': 500 * 2**30, 'free': 120 * 2**30, 'fs': 'NTFS'}],
            'wsl_list': '  NAME STATE VERSION\n* Ubuntu Running 2\n',
            'lxss': [],
            'wslconfig': '',
            'gpu': {'status': 'ok', 'devices': [{'name': 'RTX 4070', 'util_percent': 22.0, 'memory_used_mib': 2048.0, 'memory_total_mib': 12288.0, 'temperature_c': 48.0}]},
        }

    def test_fresh_agent_snapshot_skips_powershell(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            now = 1700000100.0
            (Path(tmp) / 'host-snapshot.json').write_text(json.dumps(self._agent_payload(now - 5)))
            with (patch.dict(os.environ, {'WRG_WINDOWS_AGENT_DIR': tmp}),
                  patch.object(hostbridge, 'windows_mounts', return_value={'C': '/mnt/c'}),
                  patch.object(hostbridge, 'current_distro_name', return_value='Ubuntu'),
                  patch.object(hostbridge, '_collect', side_effect=AssertionError('PowerShell must not run'))):
                snap = hostbridge.read_host_snapshot(now=now)
            self.assertEqual(snap['status'], 'ok')
            self.assertEqual(snap['source'], 'windows-agent')
            self.assertEqual(snap['memory']['available_bytes'], 12 * 2**30)
            self.assertEqual(snap['vmmem']['working_set_bytes'], 8 * 2**30)
            self.assertEqual(snap['gpu']['devices'][0]['name'], 'RTX 4070')

    def test_stale_agent_snapshot_falls_back_to_powershell(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            now = 1700000500.0
            # Older than 120s max_age -> stale
            (Path(tmp) / 'host-snapshot.json').write_text(json.dumps(self._agent_payload(now - 300)))
            fake_ps = {'memory': {'available_bytes': 10 * 2**30}, 'volumes': [], 'distros': [], 'processes': []}
            with (patch.dict(os.environ, {'WRG_WINDOWS_AGENT_DIR': tmp}),
                  patch.object(hostbridge, '_collect', return_value=fake_ps) as ps):
                snap = hostbridge.read_host_snapshot(now=now)
            ps.assert_called_once()
            self.assertEqual(snap['status'], 'ok')
            self.assertEqual(snap['source'], 'powershell-fallback')

    def test_write_wsl_heartbeat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with (patch.dict(os.environ, {'WRG_WINDOWS_AGENT_DIR': tmp}),
                  patch.object(hostbridge, 'current_distro_name', return_value='Ubuntu-24.04')):
                ok = hostbridge.write_wsl_heartbeat(1700000123.5, 'normal', 15)
            self.assertTrue(ok)
            data = json.loads((Path(tmp) / 'wsl-heartbeat.json').read_text())
            self.assertEqual(data['schema'], 1)
            self.assertEqual(data['distro'], 'Ubuntu-24.04')
            self.assertEqual(data['severity'], 'normal')
            self.assertEqual(data['timestamp'], 1700000123.5)

    def test_clock_skew_ahead_up_to_30s_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            now = 1700000100.0
            # Windows clock 12s ahead of WSL clock must still use agent snapshot
            (Path(tmp) / 'host-snapshot.json').write_text(json.dumps(self._agent_payload(now + 12)))
            with (patch.dict(os.environ, {'WRG_WINDOWS_AGENT_DIR': tmp}),
                  patch.object(hostbridge, 'windows_mounts', return_value={'C': '/mnt/c'}),
                  patch.object(hostbridge, 'current_distro_name', return_value='Ubuntu'),
                  patch.object(hostbridge, '_collect', side_effect=AssertionError('PowerShell must not run'))):
                snap = hostbridge.read_host_snapshot(now=now)
            self.assertEqual(snap['status'], 'ok')
            self.assertEqual(snap['source'], 'windows-agent')

    def test_storage_extracts_windows_agent_gpu_summary(self) -> None:
        from wsl_resource_guard.storage import _extract_host_gpu
        host_mem, gpu_sum = _extract_host_gpu({
            'gpu': {'status': 'missing', 'devices': []},
            'host': {
                'status': 'ok',
                'observed_at': 1700000100.0,
                'memory': {'available_bytes': 8 * 2**30, 'total_bytes': 32 * 2**30},
                'gpu': {
                    'status': 'ok',
                    'devices': [{'name': 'RTX 4070', 'util_percent': 35.0, 'memory_used_mib': 1024.0, 'memory_total_mib': 12288.0}],
                },
            },
        })
        self.assertEqual(host_mem['available_bytes'], 8 * 2**30)
        self.assertEqual(gpu_sum['utilization_percent'], 35.0)
        self.assertEqual(gpu_sum['used_bytes'], 1024 * 2**20)
        self.assertEqual(gpu_sum['total_bytes'], 12288 * 2**20)

    def test_enqueue_agent_toast_requires_v050_agent_and_writes_queue_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            now = 1700000100.0
            # Legacy 0.4.2 agent does not watch toast-queue -> must return False so PowerShell fallback runs.
            legacy = self._agent_payload(now - 5)
            legacy['agent_version'] = '0.4.2'
            (Path(tmp) / 'host-snapshot.json').write_text(json.dumps(legacy))
            with patch.dict(os.environ, {'WRG_WINDOWS_AGENT_DIR': tmp}):
                self.assertFalse(hostbridge.enqueue_agent_toast('T', 'B', 'App', now=now))
            # v0.5.0 agent watches toast-queue -> writes atomic JSON request cleanly.
            modern = self._agent_payload(now - 5)
            modern['agent_version'] = '0.5.0'
            (Path(tmp) / 'host-snapshot.json').write_text(json.dumps(modern))
            with patch.dict(os.environ, {'WRG_WINDOWS_AGENT_DIR': tmp}):
                self.assertTrue(hostbridge.enqueue_agent_toast('Title', 'Body', 'My.App!Id', now=now))
            files = list((Path(tmp) / 'toast-queue').glob('*.json'))
            self.assertEqual(len(files), 1)
            req = json.loads(files[0].read_text())
            self.assertEqual((req['schema'], req['title'], req['body'], req['app_id']), (1, 'Title', 'Body', 'My.App!Id'))

    def test_windows_toast_uses_agent_queue_first_and_retries_interop_fallback(self) -> None:
        import subprocess
        from wsl_resource_guard.config import Settings
        from wsl_resource_guard.notifications import Notifier
        notifier = Notifier(Settings())
        with patch.object(hostbridge, 'enqueue_agent_toast', return_value=True):
            res = notifier._deliver_windows_toast('Hello', 'World')
            self.assertTrue(res.sent)
            self.assertEqual(res.detail, 'queued via windows-agent')
        # Fallback path: retry once on transient vsock/Invalid argument error.
        fail = subprocess.CompletedProcess(['ps'], 1, b'', b'<3>WSL ERROR: UtilAcceptVsock:273: accept4 failed 110\n')
        ok = subprocess.CompletedProcess(['ps'], 0, b'', b'')
        with (patch.object(hostbridge, 'enqueue_agent_toast', return_value=False),
              patch.object(hostbridge, 'run_powershell', side_effect=[fail, ok]) as run_ps,
              patch('wsl_resource_guard.notifications.time.sleep')):
            res = notifier._deliver_windows_toast('Hello', 'World')
            self.assertTrue(res.sent)
            self.assertEqual(run_ps.call_count, 2)


if __name__ == '__main__':
    unittest.main()
