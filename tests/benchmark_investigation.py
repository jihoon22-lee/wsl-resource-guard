"""Run the read-only timeline API against an isolated 14-day SQLite fixture.

Use .venv/bin/python tests/benchmark_investigation.py as a non-root developer.
Includes ASGI, controller dispatch and a real resident owner worker, with
in-process transport and a fixture Tailscale identity. No installed services.
"""
import json
import math
import os
from pathlib import Path
import pwd
import statistics
import sys
import tempfile
import time
from types import SimpleNamespace

from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from wsl_resource_guard.owner_worker import ResidentOwnerWorker
from wsl_resource_guard.service_control import Controller
from wsl_resource_guard.storage import OwnerHistoryDB, _open_db
from wsl_resource_guard.web_server import _UnixTransportASGI
from wsl_resource_guard.webapp import create_app


def fixture(home, base, count, sessions):
    db = OwnerHistoryDB(home / '.local/state/wsl-resource-guard')
    conn = _open_db(db.path, wal=False)
    sizes = {}
    page = conn.execute('PRAGMA page_size').fetchone()[0]
    try:
        db._ensure_ready(conn)
        with conn:
            for i in range(count):
                ts = base + i * 60
                db._insert_resource_row(conn, {
                    'timestamp': ts, 'severity': 'critical', 'reasons': ['E: 디스크 여유 2.7%'],
                    'events': ['disk'], 'cadence': 60, 'boot_ref': 'f' * 36,
                    'mcp_count': sessions * 2, 'mcp_process_count': sessions * 4,
                    'mcp_groups': [
                        {'root_pid': 500 + j, 'session_root_pid': j // 2 + 10, 'provider': 'codex',
                         'project': f'project-{j//2}', 'root_name': 'node', 'rss_kib': 512,
                         'cpu_percent': i % 5, 'swap_kib': 0, 'process_count': 2}
                        for j in range(sessions * 2)
                    ],
                    'metrics': {'mem_total_kib': 20 * 2**20, 'mem_available_kib': (i % 12 + 1) * 2**20,
                                'swap_total_kib': 8 * 2**20, 'swap_free_kib': 2**20,
                                'psi_some_avg60': i % 21, 'psi_full_avg60': i % 5, 'oom_kills': i // 777,
                                'host_memory': {'available_bytes': 2**30, 'total_bytes': 32 * 2**30,
                                                'commit_used_bytes': 27 * 2**30, 'commit_limit_bytes': 36 * 2**30,
                                                'observed_at': ts - 5, 'commit_source': 'performance_info'}},
                    'sessions': [
                        {'root_pid': j + 10, 'session_id': f'{(i // 720) * sessions + j:032x}',
                         'age_seconds': (i % 720) * 60, 'provider': 'codex', 'project': f'project-{j}',
                         'rss_kib': (j + 1) * 40960 + i, 'swap_kib': j, 'process_count': 10,
                         'cpu_percent': i % 80, 'mcp_count': 2, 'mcp_rss_kib': 1024}
                        for j in range(sessions)
                    ],
                })
                if i + 1 in (1440, 7 * 1440, count):
                    sizes[str((i + 1) // 1440)] = page * conn.execute('PRAGMA page_count').fetchone()[0]
    finally:
        conn.close()
    return db.path.stat().st_size, sizes


def benchmark():
    account = pwd.getpwuid(os.geteuid())
    if not account.pw_uid:
        raise RuntimeError('Run this test as a non-root developer')
    count, sessions = 14 * 1440, 16
    base = int(time.time() // 60) * 60 - count * 60
    with tempfile.TemporaryDirectory(prefix='wrg-history-bench-') as directory:
        home = Path(directory)
        size, sizes = fixture(home, base, count, sessions)
        worker = ResidentOwnerWorker(SimpleNamespace(pw_uid=account.pw_uid, pw_name=account.pw_name,
                                                     pw_dir=directory, pw_gid=account.pw_gid))
        controller = Controller(home / 'registry.json', shared=home / 'shared')
        controller._owner_read = worker.call
        origin = 'https://fixture.example'
        app = create_app({'origin': origin, 'allowed_logins': ['owner@example.com'], 'secret_key': 'fixture'},
                         control=lambda msg: controller.dispatch(msg, 1000, 1000))
        timings = {'시점': [], '구간': []}
        try:
            with TestClient(_UnixTransportASGI(app), base_url=origin,
                            headers={'Tailscale-User-Login': 'owner@example.com'}) as client:
                for i in range(41):  # one warm-up for each operation
                    moment = base + ((i * 487) % count) * 60
                    for key, query in [('시점', f'at={moment}'),
                                       ('구간', f'start={base+i}&end={base + count * 60 - i}')]:
                        before = time.perf_counter()
                        response = client.get('/api/history/detail?' + query)
                        elapsed = (time.perf_counter() - before) * 1000
                        response.raise_for_status()
                        body = response.json()
                        if key == '시점':
                            assert body['timestamp'] == moment and len(body['sessions']) == sessions
                            assert len(body['mcp_groups']) == sessions * 2
                            assert body['mcp_groups'][-1]['session_root_pid'] == 9 + sessions
                        else:
                            assert body['samples'] == count - int(i != 0) and body['truncated']
                            assert body['sessions'][0]['peak_rss_kib'] == sessions * 40960 + count - 1
                            assert body['sessions'][0]['peak_at'] == base + (count - 1) * 60
                        if i:
                            timings[key].append(elapsed)
        finally:
            worker.close()
        results = []
        for key, values in timings.items():
            for percentile, value in [('p50', statistics.median(values)),
                                      ('p95', sorted(values)[math.ceil(.95 * len(values))-1])]:
                results.append({'name': f'{key} {percentile}', 'before': 200, 'after': round(value, 2),
                                'unit': 'ms', 'better': 'lower', 'context': '목표 상한 대비 실측, 예열 후 40회'})
        return {'samples': count, 'session_rows': count * sessions, 'db_bytes': size,
                'bytes_by_day': sizes, 'mcp_per_sample': sessions * 2, 'results': results}


if __name__ == '__main__':
    print(json.dumps(benchmark(), ensure_ascii=False))
