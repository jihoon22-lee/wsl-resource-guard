"""Provenance, migration and bounded reads for the investigation timeline."""
from pathlib import Path
import json
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from wsl_resource_guard import daemon, owner_worker
from wsl_resource_guard.config import Settings
from wsl_resource_guard.investigation import history_detail
from wsl_resource_guard.metrics import SystemMetrics
from wsl_resource_guard.processes import ProcessSnapshot, SessionUsage
from wsl_resource_guard.recent import RecentSamples, read_recent
from wsl_resource_guard.service_control import Controller, ControlError
from wsl_resource_guard.storage import OwnerHistoryDB


def example(ts, rss=1000, ident='a', *, mem=1024, psi=0, oom=0, disk=False):
    return {'timestamp': ts, 'cadence': 60, 'boot_ref': 'boot',
            'severity': 'critical' if disk else 'normal',
            'reasons': ['E: 디스크 여유 1%'] if disk else [],
            'metrics': {'mem_available_kib': mem, 'mem_total_kib': 4096, 'psi_some_avg60': psi,
                        'oom_kills': oom, 'swap_total_kib': 2048, 'swap_free_kib': mem,
                        'host': {'status': 'ok', 'observed_at': ts - 10, 'memory': {
                            'commit_source': 'performance_info', 'commit_peak_bytes': 9999,
                            'commit_limit_bytes': 12000, 'commit_used_bytes': 6000},
                            'processes': [{'name': 'private.exe'}]}},
            'sessions': [{'root_pid': 42, 'session_id': ident * 32, 'project': 'sample',
                          'age_seconds': ts - 60, 'provider': 'codex', 'rss_kib': rss, 'swap_kib': 32,
                          'process_count': 3, 'cpu_percent': 0.0, 'mcp_rss_kib': 20,
                          'mcp_count': 1, 'command': 'private.exe', 'cgroup': '/private'}]}


class InvestigationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.path = self.home / '.local/state/wsl-resource-guard'
        self.db = OwnerHistoryDB(self.path)
        self.reader = owner_worker.OwnerData(self.home)

    def add(self, row):
        self.db.append_resource_sample(row, 14)

    def detail(self, **args):
        return owner_worker.dispatch('history-detail', args, self.reader)

    def test_distinct_extrema_and_independent_alerts(self):
        self.add(example(300, disk=True))
        self.add(example(360, rss=2500, mem=2, psi=3, disk=True))
        late = example(420, mem=800, psi=10, oom=2, disk=True)
        late['reasons'].extend(['OOM kill 2건 발생', '메모리 압력 PSI 10%'])
        self.add(late)
        record, = self.db.query_history(300, bucket_seconds=300)
        self.assertEqual((record['bucket_start'], record['bucket_end'], record['samples']), (300, 420, 3))
        self.assertEqual(record['bounds']['mem_available_kib']['min_at'], 360)
        self.assertEqual(record['bounds']['psi_some_avg60']['max_at'], 420)
        self.assertEqual(record['bounds']['swap_used_kib']['max_at'], 360)
        self.assertEqual({e['kind'] for e in record['events']}, {'disk', 'oom', 'psi'})
        self.assertIn('OOM kill 2건 발생', record['reasons'])
        detail = self.detail(at=360)
        self.assertEqual((detail['previous_at'], detail['next_at']), (300, 420))
        self.assertEqual(detail['metrics']['host_memory']['commit_peak_bytes'], 9999)
        self.assertEqual(detail['metrics']['mem_available_kib'], 2)
        row, = detail['sessions']
        self.assertEqual((row['rss_kib'], row['delta_rss_kib'], row['cpu_percent'], row['mcp_rss_kib']),
                         (2500, 1500, 0.0, 20))
        self.assertEqual(detail['projects'][0]['delta_rss_kib'], 1500)
        for label in ('killable', 'session_key', 'private.exe', '/private'):
            self.assertNotIn(label, json.dumps(detail))

    def test_gaps_split_buckets_and_do_not_carry_state(self):
        self.add(example(3600, oom=7))
        self.add(example(4200, oom=2))
        later = example(4260, oom=8)
        later['boot_ref'] = 'new-boot'
        self.add(later)
        rows = self.db.query_chart(0, 3600)
        self.assertEqual([x['gap_before'] for x in rows], [False, True, True])
        self.assertEqual([x['gap_reason'] for x in rows], [None, 'interval', 'boot'])
        self.assertEqual(rows[-1]['events'], [])
        self.assertEqual(self.detail(at=3900)['status'], 'gap')
        self.assertIsNone(self.detail(at=4200)['sessions'][0]['delta_rss_kib'])
        self.assertIsNone(self.detail(at=4260)['projects'][0]['delta_rss_kib'])

    def test_replayed_sample_and_partial_project_buckets(self):
        self.add(example(3600, rss=9999))
        row = example(3660, rss=1000)
        row['sessions'][0]['projects'] = [
            {'project': '기타', 'rss_kib': 800}, {'project': 'tools', 'rss_kib': 200}]
        row['sessions'].append(dict(row['sessions'][0], session_id='b' * 32, root_pid=43,
                                    rss_kib=100, projects=[{'project': '기타', 'rss_kib': 100}]))
        self.add(row)
        self.add(example(3660, rss=128))  # replay cannot partially overwrite the original
        self.add(dict(example(3720), sessions=[]))
        missing = example(3780)
        del missing['sessions']
        self.add(missing)
        self.assertEqual(self.detail(at=3660)['sessions'][0]['rss_kib'], 1000)
        for step, since in [(300, 3601), (1800, 3660), (3600, 3601)]:
            result = self.db.query_attribution(since, step, top=1)
            self.assertEqual(result['keys'], ['기타', '기타 (합계)'])
            self.assertEqual(result['rows'], [{'timestamp': 3720, 'projects': {'기타': 450, '기타 (합계)': 100}}])
        self.assertEqual(self.db.query_attribution(3600, 300)['rows'][0]['projects']['기타'], 300)
        self.assertEqual(self.detail(start=3600, end=7200)['sessions'][0]['mean_rss_kib'], 5499.5)

    def test_mcp_summary_preserves_counts_and_excludes_private_fields(self):
        row = example(3600)
        row['mcp_groups'] = [{'root_pid': i, 'session_root_pid': 42, 'root_name': 'node',
                              'project': 'demo', 'rss_kib': 30, 'command': '/private',
                              'cpu_percent': None, 'process_count': 3} for i in range(100, 180)]
        self.add(row)
        groups = self.detail(at=3600)['mcp_groups']
        self.assertEqual(len(groups), 64)
        self.assertEqual(groups[0]['session_root_pid'], 42)
        self.assertEqual(groups[0]['process_count'], 3)
        self.assertIsNone(groups[0]['cpu_percent'])
        self.assertNotIn('command', groups[0])
        self.assertNotIn(b'/private', self.db.path.read_bytes())

    def test_project_rank_includes_sessions_beyond_the_visible_list(self):
        for ts, small in ((300, 60), (360, 70)):
            row = example(ts)
            row['sessions'] = [dict(row['sessions'][0], session_id=f'{i:032x}', root_pid=i + 10,
                                    project=str(i) if i < 100 else 'group', rss_kib=100 if i < 100 else small)
                               for i in range(103)]
            self.add(row)
        detail = self.detail(at=360)
        self.assertTrue(detail['truncated'])
        self.assertEqual(len(detail['sessions']), 100)
        self.assertEqual(detail['projects'][0], {'project': 'group', 'rss_kib': 210, 'delta_rss_kib': 30})

    def test_stale_agent_values_are_not_new_observations(self):
        settings = Settings(state_dir=str(self.path))
        host = {'schema': 1, 'observed_at': 3500, 'status': 'ok',
                'memory': {'available_bytes': 1234}, 'vmmem': {'working_set_bytes': 999},
                'gpu': {'status': 'ok', 'devices': [{'util_percent': 60}]}}
        with (patch.object(daemon, 'read_system_metrics',
                           side_effect=[SystemMetrics(t, 4096, 2048, 10, 10, 1, .1, 5, 0) for t in (3600, 3660)]),
              patch.object(daemon, 'read_host_snapshot', side_effect=[host, dict(host, status='timeout')]),
              patch.object(daemon, 'read_disks', return_value=[]), patch.object(daemon, 'read_gpu', return_value={}),
              patch.object(daemon, 'build_snapshot', return_value=ProcessSnapshot({}, [], [], {}, {})),
              patch('wsl_resource_guard.hostbridge.windows_agent_dir', return_value=None)):
            for _ in range(2):
                self.add(daemon._history_record(*daemon.sample(settings, incident_mode=True, shared_dir=self.home)))
        self.assertEqual(self.detail(at=3600)['metrics']['vmmem_bytes'], 999)
        latest = self.detail(at=3660)['metrics']
        self.assertIsNone(latest['vmmem_bytes'])
        self.assertEqual(latest['vmmem_observed_at'], 3500)
        self.assertEqual(latest['host_status'], 'timeout')
        self.assertNotIn('host_memory', latest)
        self.assertNotIn('gpu_summary', latest)

    def test_range_edges_are_exact_and_pid_reuse_is_separate(self):
        for i in range(181):
            self.add(example(3600 + i * 60, rss=i, ident='a' if i < 160 else 'b'))
        result = self.detail(start=3600 + 120, end=3600 + 170 * 60)
        self.assertEqual(result['samples'], 169)
        new, old = result['sessions']
        self.assertEqual((old['samples'], old['mean_rss_kib'], old['peak_rss_kib']), (158, 80.5, 159))
        self.assertEqual((new['samples'], new['mean_rss_kib'], new['duration_seconds']), (11, 165, 600))
        self.assertIsNone(self.detail(at=3600 + 160 * 60)['sessions'][0]['delta_rss_kib'])
        self.assertEqual(self.detail(start=7200, end=10800)['samples'], 61)

    def test_first_peak_inside_hour_and_partial_edges(self):
        for ts, rss in ((3500, 1200), (3600, 200), (3680, 800), (3750, 800),
                        (7100, 200), (7200, 800), (7260, 30), (7320, 1250)):
            self.add(example(ts, rss=rss))
        for start, end, expected in ((3501, 7260, 3680), (3500, 7260, 3500),
                                     (3750, 7200, 3750), (3800, 7200, 7200), (3600, 7320, 7320)):
            with self.subTest(start=start, end=end):
                row, = self.detail(start=start, end=end)['sessions']
                self.assertEqual(row['peak_at'], expected)
                self.assertEqual(self.detail(at=row['peak_at'])['sessions'][0]['rss_kib'], row['peak_rss_kib'])
        self.add(example(7400, rss=None))
        missing, = self.detail(start=7400, end=7460)['sessions']
        self.assertIsNone(missing['peak_at'])
        self.assertIsNone(missing['peak_rss_kib'])

    def test_older_writer_adds_and_replaces_samples_after_upgrade(self):
        self.add(example(3600))
        conn = sqlite3.connect(self.db.path)
        self.addCleanup(conn.close)
        # v0.5.1 writes the raw session table, without knowing about session_hours.
        insert = """INSERT OR REPLACE INTO session_samples
                    (ts, session_key, provider, root_pid, project, rss_kib, projects_json)
                    VALUES(?, 'codex:12:3600', 'codex', 12, 'old', ?, '[]')"""
        with conn:
            for ts, rss in [(3660, 900), (3720, 1100)]:
                conn.execute("""INSERT INTO resource_samples
                    (ts, severity, reasons_json, observations_json, pending_json)
                    VALUES(?, 'normal', '[]', '[]', '[]')""", (ts,))
                conn.execute(insert, (ts, rss))
        def legacy():
            result = self.detail(start=3600, end=7200)
            return next(row for row in result['sessions'] if row['project'] == 'old')
        self.assertEqual((legacy()['samples'], legacy()['peak_at']), (2, 3720))
        with conn:
            conn.execute(insert, (3720, 800))
        self.assertEqual((legacy()['samples'], legacy()['peak_at']), (2, 3660))
        OwnerHistoryDB._ready_paths.clear()
        self.add(example(3780))
        self.assertEqual((legacy()['samples'], legacy()['mean_rss_kib']), (2, 850))
        self.assertIsNotNone(conn.execute("SELECT 1 FROM meta WHERE key='session_hours'").fetchone())

    def test_legacy_read_then_writer_migration(self):
        row = example(120)
        for field in ('session_id', 'cpu_percent', 'process_count', 'mcp_rss_kib'):
            row['sessions'][0].pop(field)
        self.add(row)
        conn = sqlite3.connect(self.db.path)
        conn.execute("DELETE FROM meta WHERE key='session_hours'")
        conn.execute('DROP TABLE incident_samples')
        conn.execute('DROP TRIGGER rollup_session_hour')
        conn.execute('DROP TRIGGER invalidate_replaced_hour')
        conn.execute('DROP TABLE session_hours')
        for key in ('cpu_percent', 'process_count', 'mcp_rss_kib'):
            conn.execute(f'ALTER TABLE session_samples DROP COLUMN {key}')
        for key in ('events_json', 'cadence', 'boot_ref', 'mcp_groups_json', 'host_commit_peak', 'commit_source',
                    'host_status', 'session_count'):
            conn.execute(f'ALTER TABLE resource_samples DROP COLUMN {key}')
        conn.commit()
        conn.close()
        before = self.db.path.stat().st_mtime_ns
        result = self.detail(at=120)
        self.assertIsNone(result['mcp_groups'])
        self.assertEqual(self.detail(start=30, end=9000)['sessions'][0]['peak_at'], 120)
        self.assertIsNone(result['sessions'][0]['cpu_percent'])
        self.assertEqual(result['sessions'][0]['identity_quality'], 'legacy')
        self.assertEqual(self.db.query_chart(0, 300)[0]['samples'], 1)
        self.assertEqual(self.db.path.stat().st_mtime_ns, before)
        OwnerHistoryDB._ready_paths.clear()
        self.add(example(180))
        self.assertEqual(len(self.detail(start=0, end=7200)['sessions']), 2)

    def test_only_bounded_numbers_cross_both_boundaries(self):
        controller = Controller(self.home / 'registry.json')
        controller._owner_read = Mock()
        for args in ({'path': 'ignored'}, {'at': True}, {'at': float('nan')}, {'at': float('inf')},
                     {'at': -5}, {'start': 1, 'end': 1}, {'start': 0, 'end': 14 * 86400 + 1}):
            with self.assertRaises(ControlError):
                controller.dispatch({'op': 'history-detail', **args}, 1, 1)
            with self.assertRaises(ValueError):
                self.detail(**args)
        controller._owner_read.assert_not_called()
        controller.dispatch({'op': 'history-detail', 'at': 120}, 1, 1)
        controller._owner_read.assert_called_once_with('history-detail', {'at': 120})

    def test_recent_ring_and_captured_neighbors(self):
        settings = Settings(state_dir=str(self.path))
        recent = RecentSamples()
        stamp = int(time.time()) - 900
        session = SessionUsage(10, 'codex', 'codex', 'demo', 15, session_id='a' * 32, cgroup='/private')
        snap = ProcessSnapshot({}, [session], [], {}, {})
        last = (0., 0.)
        for i in range(61):
            metrics = SystemMetrics(stamp + i * 15, 4096, 2048, 10, 10, 1, .1, 5, 0)
            event = daemon.Evaluation('normal', [], [])
            if i == 9:
                event = daemon.Evaluation('critical', ['OOM kill 1건'], [], conditions=[{'key': 'critical.oom_kill'}])
            last = daemon.record_history(settings, metrics, snap, event, *last, recent)
        rows = read_recent(self.path, stamp + 900)
        self.assertEqual(len(rows), 41)
        self.assertNotIn('/private', str(rows))
        self.assertEqual(self.reader.history('10m')[-1]['timestamp'], stamp + 900)
        self.assertEqual(self.detail(at=stamp + 885)['source'], 'recent')
        captured = self.detail(at=stamp + 135)
        self.assertEqual(captured['source'], 'incident')
        self.assertEqual(captured['captures'], [stamp + 15*i for i in range(1, 18)])
        self.assertEqual(len(self.db.query_history(stamp)), 16)
        settings.incident_samples_enabled = False
        recent.observe(settings, daemon._history_record(metrics, snap, event), [{'key': 'critical.oom_kill'}])
        self.assertEqual(self.detail(at=stamp + 900)['captures'], [])
