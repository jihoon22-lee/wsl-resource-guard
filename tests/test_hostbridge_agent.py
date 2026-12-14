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


if __name__ == '__main__':
    unittest.main()
