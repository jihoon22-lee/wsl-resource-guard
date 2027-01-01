"""Observation evidence is scoped to one service invocation or process identity."""
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from wsl_resource_guard.processes import McpUsage, ProcessInfo, ProcessSnapshot, SessionUsage
from wsl_resource_guard.storage import ControllerDB
from wsl_resource_guard.trends import ProcessObserver, service_growth, _open_fd_count


class ServiceTrendTests(unittest.TestCase):
    def series(self, value):
        return [{'timestamp': i * 60, 'services': {'demo': value(i) * 2**20},
                 'generations': {'demo': 'first'}} for i in range(360)]

    def test_floor_and_slope(self):
        for value in (lambda i: 1024, lambda i: 1024 + 768 * (i >= 180),
                      lambda i: 1024 + 768 * (i == 359), lambda i: 1024 + 768 * (i == 100),
                      lambda i: 1024 + i):
            self.assertIsNone(service_growth(self.series(value), 'demo'))
        for value in (lambda i: 1024 + i * 3, lambda i: 1024 + i * 3 + 5 * (i % 2)):
            result = service_growth(self.series(value), 'demo')
            self.assertGreater(result['to_bytes'], result['from_bytes'])

    def test_restart_missing_and_gap_split_series(self):
        rows = self.series(lambda i: 1024 + i * 5)
        for row in rows[180:]:
            row['generations']['demo'] = 'next'
        self.assertIsNone(service_growth(rows, 'demo'))
        rows = self.series(lambda i: 1024 + i * 5)
        rows[180]['services'].clear()
        self.assertIsNone(service_growth(rows, 'demo'))
        del rows[180]
        self.assertIsNone(service_growth(rows, 'demo'))

    def test_controller_preserves_legacy_records_and_new_generations(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = ControllerDB(Path(tmp))
            conn = sqlite3.connect(db.path)
            conn.execute('CREATE TABLE service_memory (ts REAL, service_id TEXT, memory_bytes INTEGER, PRIMARY KEY(ts, service_id))')
            conn.execute("INSERT INTO service_memory VALUES(1,'demo',100)")
            conn.commit()
            conn.close()
            self.assertEqual(db.query_service_memory()[0]['services'], {'demo': 100})
            db.append_service_memory(61, {'demo': 200}, generations={'demo': 'first'})
            db.append_service_memory(121, {'demo': 300}, generations={'demo': 'second'})
            old, first, second = db.query_service_memory()
            self.assertNotIn('generations', old)
            self.assertEqual(first['generations']['demo'], 'first')
            self.assertEqual(second['generations']['demo'], 'second')


def snapshot(n):
    processes = {
        pid: ProcessInfo(pid, 1 if pid == 10 else 10, os.getuid(), 'node', 'S', 20, 0, 10,
                         '/private', '/demo', 'hidden', start_ticks=pid * 10)
        for pid in range(10, 11 + n)
    }
    session = SessionUsage(10, 'codex', 'codex', 'demo', 100, rss_kib=(1024 + n * 50) * 1024,
                           cpu_percent=2.5, session_id='a' * 32)
    groups = [McpUsage(i, 10, 'codex', 'demo', 'node', 100, process_count=1) for i in range(11, 11 + n)]
    return ProcessSnapshot(processes, [session], [], {pid: 10 for pid in processes}, {10: 'codex'}, groups)


class ProcessTrendTests(unittest.TestCase):
    @patch('wsl_resource_guard.trends._open_fd_count', return_value=None)
    def test_cpu_trend_only_after_contiguous_measured_values(self, _fds):
        obs = ProcessObserver()
        snap = snapshot(3)
        for i in range(23):
            snap.sessions[0].cpu_percent = None if not i else 2 * i
            trend = obs.observe(snap, 30 * i, 15)['sessions']['a' * 32]
            self.assertEqual(trend['findings'], ['cpu_percent'] if i >= 21 else [])
        snap.sessions[0].cpu_percent = None
        trend = obs.observe(snap, 690, 15)['sessions']['a' * 32]
        self.assertEqual(trend['findings'], [])

    def test_growth_evidence_and_watch_reset(self):
        obs = ProcessObserver()
        with patch('wsl_resource_guard.trends._open_fd_count', side_effect=range(200, 500, 10)):
            for i in range(21):
                result = obs.observe(snapshot(i), 30 * i, 15)
            trend = result['sessions']['a' * 32]
            self.assertEqual(set(trend['findings']), {'children', 'rss_kib', 'mcp', 'mcp_processes', 'fds'})
            self.assertEqual(trend['started'], 20)
            self.assertNotIn('hidden', str(result))
            self.assertNotIn('/private', str(result))
            self.assertEqual(obs.observe(snapshot(17), 630, 15)['sessions']['a' * 32]['exited'], 3)
            self.assertEqual(obs.observe(snapshot(20), 800, 15)['sessions']['a' * 32]['findings'], [])
            other = snapshot(20)
            other.sessions[0].session_id = 'b' * 32
            self.assertEqual(list(obs.observe(other, 830, 15)['sessions']), ['b' * 32])

    def test_only_previously_attached_idle_group_is_reported(self):
        obs = ProcessObserver()
        attached = snapshot(4)
        obs.observe(attached, 0, 15)
        del attached.processes[10]
        for proc in attached.processes.values():
            proc.ppid = 1
        alone = ProcessSnapshot(attached.processes, [], [], {}, {})
        self.assertEqual(obs.observe(alone, 30, 15)['residual'], [])
        alone.processes[11].cpu_jiffies += 1
        for i in range(2, 22):
            result = obs.observe(alone, 30 * i, 15)
        self.assertEqual(result['residual'], [{'name': 'node', 'count': 3, 'idle_seconds': 600}])
        alone.processes[12].start_ticks += 1
        alone.processes[11].cpu_jiffies += 1
        self.assertEqual(obs.observe(alone, 660, 15)['residual'], [])

    def test_fd_unavailable_or_reused(self):
        self.assertIsNone(_open_fd_count(os.getpid(), -1))
        with patch('os.scandir', side_effect=PermissionError):
            self.assertIsNone(_open_fd_count(os.getpid(), 42))
