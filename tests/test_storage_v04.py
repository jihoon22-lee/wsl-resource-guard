"""Tests for v0.4.0 M1: hybrid SQLite WAL storage, resident owner worker, N10/N11 alerts."""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import pwd
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from wsl_resource_guard import daemon, disks, history, incidents, owner_worker
from wsl_resource_guard.config import Settings
from wsl_resource_guard.metrics import SystemMetrics
from wsl_resource_guard.processes import ProcessInfo, ProcessSnapshot, SessionUsage
from wsl_resource_guard.storage import ControllerDB, OwnerHistoryDB


def _metrics(available_gib: float = 8.0, ts: float = 1000.0, **extra) -> SystemMetrics:
    total = 16 * 1024 * 1024
    avail = int(available_gib * 1024 * 1024)
    return SystemMetrics(
        timestamp=ts,
        mem_total_kib=total,
        mem_available_kib=avail,
        swap_total_kib=4 * 1024 * 1024,
        swap_free_kib=4 * 1024 * 1024,
        psi_some_avg60=extra.pop('psi_some_avg60', 0.1),
        psi_full_avg60=extra.pop('psi_full_avg60', 0.0),
        psi_status='normal',
        pswpout_pages=0,
        oom_kills=0,
        **extra,
    )


def _snapshot() -> ProcessSnapshot:
    return ProcessSnapshot({}, [], [], {}, {})


class HybridStorageTests(unittest.TestCase):
    def test_owner_history_db_roundtrip_and_host_gpu_metrics(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            now = 1_750_000_000.0
            m = _metrics(6.0, ts=now)
            m.host = {
                'schema': 1, 'status': 'ok', 'observed_at': now,
                'memory': {'available_bytes': 8 * 2**30, 'total_bytes': 32 * 2**30,
                           'commit_used_bytes': 18 * 2**30, 'commit_limit_bytes': 40 * 2**30},
                'processes': [{'name': 'SecretApp', 'working_set_bytes': 1024}],
            }
            m.gpu = {
                'status': 'ok', 'observed_at': now,
                'devices': [{'name': 'RTX', 'memory_used_bytes': 4 * 2**30,
                             'memory_total_bytes': 24 * 2**30, 'utilization_percent': 35.0}],
            }
            rec = daemon._history_record(m, _snapshot(), daemon.Evaluation('normal', [], []))
            daemon.append_history(state, rec, retention_days=14)
            db_path = state / 'history.db'
            self.assertTrue(db_path.is_file())
            self.assertEqual(db_path.stat().st_mode & 0o777, 0o600)
            rows = history.read_history(state, now - 60)
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual(row['metrics']['host_memory']['available_bytes'], 8 * 2**30)
            self.assertEqual(row['metrics']['gpu_summary']['used_bytes'], 4 * 2**30)
            self.assertEqual(row['metrics']['gpu_summary']['utilization_percent'], 35.0)
            # Windows process names must never be stored in history.
            self.assertNotIn('SecretApp', json.dumps(row))

    def test_owner_history_db_imports_legacy_jsonl_once_and_preserves_files(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            base = 1_750_000_000.0
            legacy_hist = state / 'history-2026-06-15.jsonl'
            legacy_rec = {
                'timestamp': base,
                'severity': 'warning',
                'reasons': ['가용 RAM 3.0 GiB'],
                'observations': [],
                'metrics': _metrics(3.0, ts=base).to_dict(),
                'sessions': [{
                    'provider': 'claude', 'root_pid': 42, 'root_name': 'claude',
                    'project': 'alpha', 'age_seconds': 300.0, 'rss_kib': 2 * 1048576,
                    'swap_kib': 0, 'mcp_count': 2, 'persistent': False,
                    'projects': [{'project': 'alpha', 'rss_kib': 2 * 1048576}],
                }],
            }
            legacy_hist.write_text(json.dumps(legacy_rec) + '\n')
            legacy_disk = state / 'disk-history-2026-06-15.jsonl'
            legacy_disk.write_text(json.dumps({
                'timestamp': base,
                'disks': [{'id': 'C:', 'name': 'C:', 'kind': 'windows', 'status': 'ok',
                           'available_bytes': 100 * 2**30, 'total_bytes': 500 * 2**30}],
            }) + '\n')

            # Writing a new sample triggers 1-time import while keeping legacy files intact.
            new_rec = daemon._history_record(_metrics(10.0, ts=base + 60), _snapshot(),
                                             daemon.Evaluation('normal', [], []))
            daemon.append_history(state, new_rec, retention_days=14)
            self.assertTrue(legacy_hist.exists())
            self.assertTrue(legacy_disk.exists())

            rows = history.read_history(state, base - 10)
            self.assertEqual([r['timestamp'] for r in rows], [base, base + 60])
            attr = history.memory_attribution(state, base - 10, 60)
            self.assertEqual(attr['keys'], ['alpha'])
            sess = history.session_history(state, base - 10, now=base + 120)
            self.assertEqual(len(sess), 1)
            self.assertEqual(sess[0]['project'], 'alpha')
            daily = disks.daily_disk_records(state, 14)
            self.assertEqual(len(daily), 1)
            self.assertEqual(daily[0]['date'], '2026-06-15')

    @unittest.skipIf(os.geteuid() == 0, 'Root bypasses directory 0500 read-only checks')
    def test_owner_history_db_reads_on_readonly_directory(self):
        import sqlite3
        from wsl_resource_guard.storage import _open_db

        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            now = 1_750_000_000.0
            rec = daemon._history_record(_metrics(7.5, ts=now), _snapshot(), daemon.Evaluation('normal', [], []))
            rec['sessions'] = [{
                'provider': 'codex', 'root_pid': 77, 'root_name': 'codex',
                'project': 'demo', 'age_seconds': 60.0, 'rss_kib': 512 * 1024,
                'swap_kib': 0, 'mcp_count': 1, 'persistent': False,
                'projects': [{'project': 'demo', 'rss_kib': 512 * 1024}],
            }]
            db = OwnerHistoryDB(state)
            db.append_resource_sample(rec, retention_days=14)
            db.append_disk_sample(now, [{
                'id': 'C:', 'name': 'C:', 'kind': 'windows', 'status': 'ok',
                'available_bytes': 100 * 2**30, 'total_bytes': 500 * 2**30,
            }], retention_days=14)

            # Confirm DELETE journal mode so history.db has no -wal/-shm sidecars.
            check_conn = sqlite3.connect(str(db.path))
            try:
                mode = check_conn.execute('PRAGMA journal_mode').fetchone()[0]
                self.assertEqual(str(mode).lower(), 'delete')
            finally:
                check_conn.close()

            # Simulate systemd ProtectHome=read-only via chmod 0500 on directory & 0400 on file.
            os.chmod(db.path, 0o400)
            os.chmod(state, 0o500)
            try:
                self.assertEqual(len(db.query_history(now - 60)), 1)
                self.assertEqual(db.query_attribution(now - 60, 60)['keys'], ['demo'])
                self.assertEqual(len(db.query_session_history(now - 60, now=now + 60)), 1)
                self.assertEqual(len(db.query_daily_disks(14)), 1)
                self.assertEqual(len(db.query_recent_disks(now - 60)), 1)
            finally:
                os.chmod(state, 0o700)
                os.chmod(db.path, 0o600)

            # Also verify fallback when an existing WAL-mode DB sits on a read-only mount.
            wal_conn = _open_db(db.path, wal=True)
            try:
                wal_conn.execute('SELECT COUNT(*) FROM resource_samples').fetchone()
            finally:
                wal_conn.close()
            os.chmod(db.path, 0o400)
            os.chmod(state, 0o500)
            try:
                self.assertEqual(len(db.query_history(now - 60)), 1)
                self.assertEqual(len(db.query_recent_disks(now - 60)), 1)
            finally:
                os.chmod(state, 0o700)
                os.chmod(db.path, 0o600)

    def test_controller_db_roundtrip_and_legacy_import(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'service-memory-2026-06-15.jsonl').write_text(
                json.dumps({'timestamp': 1000.0, 'services': {'app1': 1024}}) + '\n'
            )
            (root / 'audit.jsonl').write_text(
                json.dumps({'time': '2026-06-15T00:00:00+00:00', 'uid': 1000, 'actor': 'owner',
                            'op': 'action', 'id': 'app1', 'action': 'restart', 'ok': True, 'error': ''}) + '\n'
            )
            db = ControllerDB(root)
            db.append_service_memory(1060.0, {'app1': 2048}, retention_days=14)
            db.append_audit({'time': '2026-06-15T00:01:00+00:00', 'uid': 1000, 'actor': 'owner',
                             'op': 'register', 'id': 'app2', 'action': '', 'ok': True, 'error': ''})
            self.assertEqual((root / 'controller.db').stat().st_mode & 0o777, 0o600)
            mem = db.query_service_memory()
            self.assertEqual([r['timestamp'] for r in mem], [1000.0, 1060.0])
            audit = db.query_audit(10)
            self.assertEqual([r['id'] for r in audit], ['app1', 'app2'])


class ResidentWorkerTests(unittest.TestCase):
    @unittest.skipIf(os.geteuid() == 0, 'Checkout is deliberately untrusted by root')
    def test_resident_worker_reuses_process_and_recovers_after_crash(self):
        account = pwd.getpwuid(os.geteuid())
        with tempfile.TemporaryDirectory() as directory:
            owner = SimpleNamespace(pw_uid=account.pw_uid, pw_gid=account.pw_gid,
                                    pw_name=account.pw_name, pw_dir=directory)
            worker = owner_worker.ResidentOwnerWorker(owner)
            try:
                first = worker.call('context')
                pid1 = worker._proc.pid
                second = worker.call('context')
                pid2 = worker._proc.pid
                self.assertEqual(pid1, pid2)
                self.assertEqual(first['state'], {})
                self.assertEqual(second['state'], {})
                # ValueError is propagated without killing the resident process.
                with self.assertRaises(ValueError):
                    worker.call('read', {'path': '/etc/shadow'})
                self.assertEqual(worker._proc.pid, pid1)
                # Killing the worker triggers transparent respawn on the next call.
                worker._proc.kill()
                worker._proc.wait(timeout=2)
                third = worker.call('context')
                self.assertEqual(third['state'], {})
                self.assertNotEqual(worker._proc.pid, pid1)
            finally:
                worker.close()


class AlertPolicyV04Tests(unittest.TestCase):
    def test_n10_critical_hysteresis_and_reescalation_suppression(self):
        settings = Settings(warning_available_gib=4.0, critical_available_gib=2.0,
                            critical_reminder_seconds=900, escalation_cooldown_seconds=900)
        # Without previous_critical, 2.2 GiB is warning (above 2.0 critical).
        ev1 = daemon.evaluate(_metrics(2.2, ts=100), _snapshot(), settings)
        self.assertEqual(ev1.severity, 'normal')  # still in sustain for warning
        # With previous_critical, 2.2 GiB stays critical (2.0 + 0.5 hysteresis = 2.5 GiB).
        ev2 = daemon.evaluate(_metrics(2.2, ts=100), _snapshot(), settings,
                              previous_critical={'critical.available_ram'})
        self.assertEqual(ev2.severity, 'critical')
        # Above hysteresis margin (2.6 GiB), drops out of critical.
        ev3 = daemon.evaluate(_metrics(2.6, ts=100), _snapshot(), settings,
                              previous_critical={'critical.available_ram'})
        self.assertNotEqual(ev3.severity, 'critical')

        # Incident re-escalation within critical_reminder_seconds must NOT bump revision.
        store = {'version': 1, 'updated_at': 0, 'incidents': []}
        snap = _snapshot()
        store = incidents.reconcile(store, [{'key': 'critical.available_ram', 'severity': 'critical',
                                             'reason': '가용 RAM 1.8 GiB'}],
                                    snap, _metrics(1.8, ts=1000), settings, boot='b1')
        rev1 = store['incidents'][0]['revision']
        store = incidents.reconcile(store, [{'key': 'warning.available_ram', 'severity': 'warning',
                                             'reason': '가용 RAM 3.0 GiB'}],
                                    snap, _metrics(3.0, ts=1100), settings, boot='b1')
        self.assertEqual(store['incidents'][0]['revision'], rev1)
        # Re-escalates 200s later (< 900s critical_reminder_seconds): revision stays unchanged!
        store = incidents.reconcile(store, [{'key': 'critical.available_ram', 'severity': 'critical',
                                             'reason': '가용 RAM 1.9 GiB'}],
                                    snap, _metrics(1.9, ts=1200), settings, boot='b1')
        self.assertEqual(store['incidents'][0]['severity'], 'critical')
        self.assertEqual(store['incidents'][0]['revision'], rev1)
        # Re-escalates after 900s: now bumps revision.
        store = incidents.reconcile(store, [{'key': 'warning.available_ram', 'severity': 'warning',
                                             'reason': '가용 RAM 3.0 GiB'}],
                                    snap, _metrics(3.0, ts=1950), settings, boot='b1')
        store = incidents.reconcile(store, [{'key': 'critical.available_ram', 'severity': 'critical',
                                             'reason': '가용 RAM 1.8 GiB'}],
                                    snap, _metrics(1.8, ts=2000), settings, boot='b1')
        self.assertEqual(store['incidents'][0]['revision'], rev1 + 1)

    def test_n11_host_unobservable_alerts_after_ten_minutes_only_when_relevant(self):
        settings = Settings()
        # Pure non-interop Linux (never observed, unavailable): no N11 alert.
        m_linux = _metrics(8.0, ts=2000)
        m_linux.host = {'schema': 1, 'status': 'unavailable', 'error': 'interop unavailable', 'observed_at': None}
        ev_linux = daemon.evaluate(m_linux, _snapshot(), settings, host_unobservable_since=1000)
        self.assertEqual(ev_linux.severity, 'normal')

        # Host was previously observed, now timing out for 5 minutes: no alert yet.
        m_fail = _metrics(8.0, ts=1300)
        m_fail.host = {'schema': 1, 'status': 'timeout', 'error': 'timeout', 'observed_at': 900}
        ev_early = daemon.evaluate(m_fail, _snapshot(), settings, host_unobservable_since=1000)
        self.assertEqual(ev_early.severity, 'normal')

        # Failing for >= 10 minutes: raises warning.host_unobservable.
        m_fail2 = _metrics(8.0, ts=1600)
        m_fail2.host = {'schema': 1, 'status': 'timeout', 'error': 'timeout', 'observed_at': 900}
        ev_alert = daemon.evaluate(m_fail2, _snapshot(), settings, host_unobservable_since=1000)
        self.assertEqual(ev_alert.severity, 'warning')
        self.assertTrue(any(c['key'] == 'warning.host_unobservable' for c in ev_alert.conditions))


if __name__ == '__main__':
    unittest.main()
