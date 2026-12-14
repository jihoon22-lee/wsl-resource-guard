"""Hybrid SQLite (WAL) time-series and audit storage with automatic JSONL import.

Uses Python's built-in sqlite3 (zero external dependencies). Small hot hand-off
files (state.json, incidents.json, delivery.json) remain atomic JSON.
"""
from __future__ import annotations

from datetime import datetime
import json
import math
import os
from pathlib import Path
import sqlite3
import stat
import time

from .metrics import psi_status
from .safe_read import iter_text_lines, read_text

SCHEMA_VERSION = '1'
HISTORY_DB_NAME = 'history.db'
CONTROLLER_DB_NAME = 'controller.db'
SEVERITY_RANK = {'normal': 0, 'warning': 1, 'critical': 2}


def _ensure_regular_or_absent(path: Path) -> None:
    """Reject symlinks, FIFOs, and directories before sqlite3 opens the path."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode):
        raise OSError(f'Storage path is not a regular file: {path.name}')


def _open_db(path: Path, *, readonly: bool = False, wal: bool = True) -> sqlite3.Connection:
    _ensure_regular_or_absent(path)
    if readonly:
        if not path.exists():
            raise FileNotFoundError(path)
        uri = f'file:{path.as_posix()}?mode=ro'
        conn = sqlite3.connect(uri, uri=True, timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute('PRAGMA busy_timeout = 5000')
            conn.execute('PRAGMA query_only = ON')
            # Probe read access immediately: a WAL-mode DB on a read-only mount
            # (e.g. systemd ProtectHome=read-only) raises OperationalError here.
            conn.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchone()
            return conn
        except sqlite3.OperationalError:
            conn.close()
            imm_uri = f'file:{path.as_posix()}?mode=ro&immutable=1'
            conn = sqlite3.connect(imm_uri, uri=True, timeout=5.0, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            return conn
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
    else:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    conn = sqlite3.connect(str(path), timeout=5.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode = WAL' if wal else 'PRAGMA journal_mode = DELETE')
    conn.execute('PRAGMA synchronous = NORMAL')
    conn.execute('PRAGMA busy_timeout = 5000')
    conn.execute('PRAGMA temp_store = MEMORY')
    return conn


def _finite_float(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if math.isfinite(val) else None


def _finite_int(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    return int(value)


def _extract_host_gpu(metrics: dict) -> tuple[dict, dict]:
    """Extract numeric-only Windows host & GPU summaries (never process names or paths)."""
    host = metrics.get('host_memory') if isinstance(metrics.get('host_memory'), dict) else None
    if host is None and isinstance(metrics.get('host'), dict):
        raw_host = metrics['host']
        mem = raw_host.get('memory') if isinstance(raw_host.get('memory'), dict) else {}
        if raw_host.get('status') == 'ok' and _finite_float(raw_host.get('observed_at')) is not None:
            host = {
                'available_bytes': _finite_int(mem.get('available_bytes')),
                'total_bytes': _finite_int(mem.get('total_bytes')),
                'commit_used_bytes': _finite_int(mem.get('commit_used_bytes')),
                'commit_limit_bytes': _finite_int(mem.get('commit_limit_bytes')),
                'observed_at': _finite_float(raw_host.get('observed_at')),
            }
    gpu = metrics.get('gpu_summary') if isinstance(metrics.get('gpu_summary'), dict) else None
    if gpu is None:
        raw_gpu = metrics.get('gpu') if isinstance(metrics.get('gpu'), dict) else None
        raw_host = metrics.get('host') if isinstance(metrics.get('host'), dict) else {}
        if (not raw_gpu or raw_gpu.get('status') != 'ok') and isinstance(raw_host.get('gpu'), dict):
            raw_gpu = dict(raw_host['gpu'])
            raw_gpu.setdefault('observed_at', raw_host.get('observed_at'))
        devices = raw_gpu.get('devices') if isinstance(raw_gpu, dict) and isinstance(raw_gpu.get('devices'), list) else []
        if isinstance(raw_gpu, dict) and raw_gpu.get('status') == 'ok' and devices and _finite_float(raw_gpu.get('observed_at')) is not None:
            used_clean: list[int] = []
            tot_clean: list[int] = []
            util_clean: list[float] = []
            for d in devices:
                if not isinstance(d, dict):
                    continue
                used_b = _finite_int(d.get('memory_used_bytes'))
                if used_b is None:
                    used_m = _finite_float(d.get('memory_used_mib'))
                    if used_m is not None:
                        used_b = int(used_m * 2**20)
                if used_b is not None:
                    used_clean.append(used_b)
                tot_b = _finite_int(d.get('memory_total_bytes'))
                if tot_b is None:
                    tot_m = _finite_float(d.get('memory_total_mib'))
                    if tot_m is not None:
                        tot_b = int(tot_m * 2**20)
                if tot_b is not None:
                    tot_clean.append(tot_b)
                util = _finite_float(d.get('utilization_percent'))
                if util is None:
                    util = _finite_float(d.get('util_percent'))
                if util is not None:
                    util_clean.append(util)
            gpu = {
                'used_bytes': sum(used_clean) if used_clean else None,
                'total_bytes': sum(tot_clean) if tot_clean else None,
                'utilization_percent': max(util_clean) if util_clean else None,
                'observed_at': _finite_float(raw_gpu.get('observed_at')),
            }
    return host or {}, gpu or {}


def _extract_pressure(metrics: dict) -> tuple[float | None, float | None]:
    pressure = metrics.get('pressure') if isinstance(metrics.get('pressure'), dict) else {}
    cpu = pressure.get('cpu') if isinstance(pressure.get('cpu'), dict) else {}
    io = pressure.get('io') if isinstance(pressure.get('io'), dict) else {}
    cpu_some = _finite_float(cpu.get('some_avg60')) if cpu.get('status') == 'normal' else None
    io_some = _finite_float(io.get('some_avg60')) if io.get('status') == 'normal' else None
    return cpu_some, io_some


def _row_to_history_record(row: sqlite3.Row) -> dict:
    metrics: dict[str, object] = {
        'timestamp': row['ts'],
        'mem_total_kib': row['mem_total_kib'],
        'mem_available_kib': row['mem_available_kib'],
        'swap_total_kib': row['swap_total_kib'],
        'swap_free_kib': row['swap_free_kib'],
        'psi_some_avg60': row['psi_some_avg60'],
        'psi_full_avg60': row['psi_full_avg60'],
        'psi_status': row['psi_status'] or 'legacy',
        'swap_in_mib_per_minute': row['swap_in_mib_per_minute'] or 0.0,
        'swap_out_mib_per_minute': row['swap_out_mib_per_minute'] or 0.0,
        'oom_kills': row['oom_kills'] or 0,
        'vmmem_bytes': row['vmmem_bytes'],
        'vmmem_observed_at': row['vmmem_observed_at'] or 0.0,
    }
    if row['host_observed_at'] is not None:
        metrics['host_memory'] = {
            'available_bytes': row['host_avail_bytes'],
            'total_bytes': row['host_total_bytes'],
            'commit_used_bytes': row['host_commit_used'],
            'commit_limit_bytes': row['host_commit_limit'],
            'observed_at': row['host_observed_at'],
        }
    if row['gpu_observed_at'] is not None:
        metrics['gpu_summary'] = {
            'used_bytes': row['gpu_used_bytes'],
            'total_bytes': row['gpu_total_bytes'],
            'utilization_percent': row['gpu_util'],
            'observed_at': row['gpu_observed_at'],
        }
    if row['cpu_psi_some'] is not None or row['io_psi_some'] is not None:
        metrics['pressure'] = {
            'cpu': {'some_avg60': row['cpu_psi_some'], 'status': 'normal' if row['cpu_psi_some'] is not None else 'missing'},
            'io': {'some_avg60': row['io_psi_some'], 'status': 'normal' if row['io_psi_some'] is not None else 'missing'},
        }
    return {
        'timestamp': row['ts'],
        'severity': row['severity'],
        'reasons': json.loads(row['reasons_json']) if row['reasons_json'] else [],
        'observations': json.loads(row['observations_json']) if row['observations_json'] else [],
        'metrics': metrics,
    }


class OwnerHistoryDB:
    """Owner-side SQLite WAL database for resource, session, host/GPU, and disk history."""

    def __init__(self, state_path: Path):
        self.state_path = Path(state_path)
        self.path = self.state_path / HISTORY_DB_NAME

    @classmethod
    def exists(cls, state_path: Path) -> bool:
        path = Path(state_path) / HISTORY_DB_NAME
        try:
            return stat.S_ISREG(os.lstat(path).st_mode)
        except OSError:
            return False

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS resource_samples (
                ts REAL PRIMARY KEY,
                severity TEXT NOT NULL,
                reasons_json TEXT NOT NULL,
                observations_json TEXT NOT NULL,
                pending_json TEXT NOT NULL,
                mem_total_kib INTEGER,
                mem_available_kib INTEGER,
                swap_total_kib INTEGER,
                swap_free_kib INTEGER,
                psi_some_avg60 REAL,
                psi_full_avg60 REAL,
                psi_status TEXT,
                swap_in_mib_per_minute REAL,
                swap_out_mib_per_minute REAL,
                oom_kills INTEGER,
                vmmem_bytes INTEGER,
                vmmem_observed_at REAL,
                host_avail_bytes INTEGER,
                host_total_bytes INTEGER,
                host_commit_used INTEGER,
                host_commit_limit INTEGER,
                host_observed_at REAL,
                gpu_used_bytes INTEGER,
                gpu_total_bytes INTEGER,
                gpu_util REAL,
                gpu_observed_at REAL,
                cpu_psi_some REAL,
                io_psi_some REAL,
                mcp_rss_kib INTEGER,
                mcp_count INTEGER,
                mcp_process_count INTEGER
            );
            CREATE TABLE IF NOT EXISTS session_samples (
                ts REAL NOT NULL,
                session_key TEXT NOT NULL,
                provider TEXT,
                root_pid INTEGER,
                root_name TEXT,
                project TEXT,
                started_at REAL,
                rss_kib INTEGER,
                swap_kib INTEGER,
                mcp_count INTEGER,
                persistent INTEGER,
                projects_json TEXT NOT NULL,
                PRIMARY KEY (ts, session_key)
            );
            CREATE INDEX IF NOT EXISTS idx_session_samples_key_ts
                ON session_samples(session_key, ts);
            CREATE TABLE IF NOT EXISTS disk_samples (
                ts REAL PRIMARY KEY,
                day TEXT NOT NULL,
                disks_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_disk_samples_day_ts
                ON disk_samples(day, ts);
        """)
        conn.execute('INSERT OR IGNORE INTO meta(key, value) VALUES (?, ?)', ('schema_version', SCHEMA_VERSION))

    def _insert_resource_row(self, conn: sqlite3.Connection, record: dict) -> None:
        ts = _finite_float(record.get('timestamp'))
        metrics = record.get('metrics')
        if ts is None or not isinstance(metrics, dict):
            return
        host, gpu = _extract_host_gpu(metrics)
        cpu_some, io_some = _extract_pressure(metrics)
        conn.execute(
            """INSERT OR REPLACE INTO resource_samples (
                ts, severity, reasons_json, observations_json, pending_json,
                mem_total_kib, mem_available_kib, swap_total_kib, swap_free_kib,
                psi_some_avg60, psi_full_avg60, psi_status,
                swap_in_mib_per_minute, swap_out_mib_per_minute, oom_kills,
                vmmem_bytes, vmmem_observed_at,
                host_avail_bytes, host_total_bytes, host_commit_used, host_commit_limit, host_observed_at,
                gpu_used_bytes, gpu_total_bytes, gpu_util, gpu_observed_at,
                cpu_psi_some, io_psi_some,
                mcp_rss_kib, mcp_count, mcp_process_count
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                ts,
                str(record.get('severity') or 'unknown'),
                json.dumps(list(record.get('reasons') or []), ensure_ascii=False, separators=(',', ':')),
                json.dumps(list(record.get('observations') or []), ensure_ascii=False, separators=(',', ':')),
                json.dumps(list(record.get('pending_reasons') or []), ensure_ascii=False, separators=(',', ':')),
                _finite_int(metrics.get('mem_total_kib')),
                _finite_int(metrics.get('mem_available_kib')),
                _finite_int(metrics.get('swap_total_kib')),
                _finite_int(metrics.get('swap_free_kib')),
                _finite_float(metrics.get('psi_some_avg60')),
                _finite_float(metrics.get('psi_full_avg60')),
                psi_status(metrics),
                _finite_float(metrics.get('swap_in_mib_per_minute')),
                _finite_float(metrics.get('swap_out_mib_per_minute')),
                _finite_int(metrics.get('oom_kills')),
                _finite_int(metrics.get('vmmem_bytes')),
                _finite_float(metrics.get('vmmem_observed_at')),
                host.get('available_bytes'),
                host.get('total_bytes'),
                host.get('commit_used_bytes'),
                host.get('commit_limit_bytes'),
                host.get('observed_at'),
                gpu.get('used_bytes'),
                gpu.get('total_bytes'),
                gpu.get('utilization_percent'),
                gpu.get('observed_at'),
                cpu_some,
                io_some,
                _finite_int(record.get('mcp_rss_kib')) or 0,
                _finite_int(record.get('mcp_count')) or 0,
                _finite_int(record.get('mcp_process_count')) or 0,
            ),
        )
        for session in record.get('sessions') or []:
            if not isinstance(session, dict):
                continue
            age = _finite_float(session.get('age_seconds'))
            pid = _finite_int(session.get('root_pid'))
            if age is None or pid is None:
                continue
            started_bucket = round((ts - age) / 60) * 60
            provider = str(session.get('provider') or '')
            key = f'{provider}:{pid}:{started_bucket:.0f}'
            projects = session.get('projects') if isinstance(session.get('projects'), list) else []
            compact_projects = [
                {'project': str(p.get('project') or '(unknown)'), 'rss_kib': _finite_int(p.get('rss_kib')) or 0}
                for p in projects if isinstance(p, dict)
            ]
            if not compact_projects:
                compact_projects = [
                    {'project': str(session.get('project') or '(unknown)'),
                     'rss_kib': _finite_int(session.get('rss_kib')) or 0}
                ]
            conn.execute(
                """INSERT OR REPLACE INTO session_samples (
                    ts, session_key, provider, root_pid, root_name, project,
                    started_at, rss_kib, swap_kib, mcp_count, persistent, projects_json
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    ts, key, provider, pid,
                    str(session.get('root_name') or ''),
                    str(session.get('project') or '(unknown)'),
                    ts - age,
                    _finite_int(session.get('rss_kib')) or 0,
                    _finite_int(session.get('swap_kib')) or 0,
                    _finite_int(session.get('mcp_count')) or 0,
                    1 if session.get('persistent') else 0,
                    json.dumps(compact_projects, ensure_ascii=False, separators=(',', ':')),
                ),
            )

    def _import_legacy_if_needed(self, conn: sqlite3.Connection) -> None:
        row = conn.execute("SELECT value FROM meta WHERE key = 'jsonl_imported'").fetchone()
        if row is not None:
            return
        deadline = time.monotonic() + 15.0
        for path in sorted(self.state_path.glob('history-*.jsonl')):
            try:
                for line in iter_text_lines(path, max_line_bytes=1024 * 1024, deadline=deadline):
                    try:
                        record = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if isinstance(record, dict):
                        self._insert_resource_row(conn, record)
            except OSError:
                continue
        for path in sorted(self.state_path.glob('disk-history-*.jsonl')):
            day = path.stem.removeprefix('disk-history-')
            try:
                text = read_text(path, max_bytes=16 * 1024 * 1024, errors='replace')
            except OSError:
                continue
            for line in text.splitlines():
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict) and isinstance(record.get('disks'), list):
                    ts = _finite_float(record.get('timestamp'))
                    if ts is not None:
                        conn.execute(
                            'INSERT OR IGNORE INTO disk_samples(ts, day, disks_json) VALUES (?,?,?)',
                            (ts, day, json.dumps(record['disks'], ensure_ascii=False, separators=(',', ':'))),
                        )
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('jsonl_imported', ?)", (str(time.time()),))

    def append_resource_sample(self, record: dict, retention_days: int) -> None:
        # DELETE journal mode keeps history.db a single file readable via O_RDONLY
        # from systemd ProtectHome=read-only sandboxes without needing -shm writes.
        conn = _open_db(self.path, wal=False)
        try:
            with conn:
                self._init_schema(conn)
                self._import_legacy_if_needed(conn)
                self._insert_resource_row(conn, record)
                ts = _finite_float(record.get('timestamp')) or time.time()
                cutoff = ts - max(1, retention_days) * 86400
                conn.execute('DELETE FROM resource_samples WHERE ts < ?', (cutoff,))
                conn.execute('DELETE FROM session_samples WHERE ts < ?', (cutoff,))
        finally:
            conn.close()

    def append_disk_sample(self, ts: float, disks: list[dict], retention_days: int) -> None:
        if not disks:
            return
        day = datetime.fromtimestamp(ts).astimezone().strftime('%Y-%m-%d')
        conn = _open_db(self.path, wal=False)
        try:
            with conn:
                self._init_schema(conn)
                self._import_legacy_if_needed(conn)
                conn.execute(
                    'INSERT OR REPLACE INTO disk_samples(ts, day, disks_json) VALUES (?,?,?)',
                    (ts, day, json.dumps(disks, ensure_ascii=False, separators=(',', ':'))),
                )
                cutoff = ts - max(1, retention_days) * 86400
                conn.execute('DELETE FROM disk_samples WHERE ts < ?', (cutoff,))
        finally:
            conn.close()

    def query_history(self, since: float, *, bucket_seconds: int = 0,
                      limit: int | None = None, severity: str | None = None) -> list[dict]:
        from .history import downsample
        conn = _open_db(self.path, readonly=True)
        try:
            clauses = ['ts >= ?']
            params: list[object] = [since]
            if severity is not None:
                clauses.append('severity = ?')
                params.append(severity)
            where = ' AND '.join(clauses)
            if bucket_seconds <= 0 and limit is not None:
                rows = conn.execute(
                    f'SELECT * FROM resource_samples WHERE {where} ORDER BY ts DESC LIMIT ?',
                    (*params, limit),
                ).fetchall()
                return [_row_to_history_record(r) for r in reversed(rows)]
            rows = conn.execute(f'SELECT * FROM resource_samples WHERE {where} ORDER BY ts ASC', params).fetchall()
            records = [_row_to_history_record(r) for r in rows]
            if bucket_seconds > 0:
                return downsample(records, bucket_seconds)
            return records
        finally:
            conn.close()

    def query_attribution(self, since: float, bucket_seconds: int, top: int = 7) -> dict:
        step = bucket_seconds or 60
        conn = _open_db(self.path, readonly=True)
        try:
            rows = conn.execute(
                'SELECT ts, projects_json FROM session_samples WHERE ts >= ? ORDER BY ts ASC',
                (since,),
            ).fetchall()
        finally:
            conn.close()
        per_ts: dict[float, dict[str, int]] = {}
        for row in rows:
            ts = float(row['ts'])
            usage = per_ts.setdefault(ts, {})
            for part in json.loads(row['projects_json'] or '[]'):
                name = str(part.get('project') or '(unknown)')
                usage[name] = usage.get(name, 0) + int(part.get('rss_kib') or 0)
        buckets: dict[int, dict] = {}
        for ts, usage in sorted(per_ts.items()):
            key = int(ts // step)
            acc = buckets.setdefault(key, {'timestamp': ts, 'n': 0, 'sum': {}, 'peak': {}})
            acc['timestamp'] = max(acc['timestamp'], ts)
            acc['n'] += 1
            for name, kib in usage.items():
                acc['sum'][name] = acc['sum'].get(name, 0) + kib
                acc['peak'][name] = max(acc['peak'].get(name, 0), kib)
        peaks: dict[str, int] = {}
        for acc in buckets.values():
            for name, kib in acc['peak'].items():
                peaks[name] = max(peaks.get(name, 0), kib)
        keep = [name for name, _ in sorted(peaks.items(), key=lambda kv: -kv[1])[:top]]
        keys = keep + (['기타'] if len(peaks) > len(keep) else [])
        out_rows = []
        for _, acc in sorted(buckets.items()):
            sums: dict[str, int] = {}
            for name, kib in acc['sum'].items():
                label = name if name in keep else '기타'
                sums[label] = sums.get(label, 0) + kib
            out_rows.append({'timestamp': acc['timestamp'],
                             'projects': {k: round(v / acc['n']) for k, v in sums.items()}})
        return {'keys': keys, 'rows': out_rows}

    def query_session_history(self, since: float, now: float | None = None,
                              active_gap: float = 300) -> list[dict]:
        conn = _open_db(self.path, readonly=True)
        try:
            rows = conn.execute(
                """SELECT session_key, provider, root_pid, root_name, project,
                          MIN(started_at) AS started_at,
                          MIN(ts) AS first_seen,
                          MAX(ts) AS last_seen,
                          MAX(rss_kib) AS peak_rss_kib,
                          MAX(mcp_count) AS peak_mcp_count,
                          MAX(persistent) AS persistent
                   FROM session_samples
                   GROUP BY session_key
                   HAVING MAX(ts) >= ?
                   ORDER BY MAX(ts) DESC""",
                (since,),
            ).fetchall()
        finally:
            conn.close()
        current = now if now is not None else time.time()
        return [
            {
                'provider': row['provider'],
                'root_pid': row['root_pid'],
                'root_name': row['root_name'],
                'project': row['project'],
                'started_at': row['started_at'],
                'first_seen': row['first_seen'],
                'last_seen': row['last_seen'],
                'peak_rss_kib': row['peak_rss_kib'],
                'peak_mcp_count': row['peak_mcp_count'],
                'persistent': bool(row['persistent']),
                'ended': current - row['last_seen'] > active_gap,
                'duration_seconds': max(0.0, row['last_seen'] - row['started_at']),
            }
            for row in rows
        ]

    def query_daily_disks(self, days: int) -> list[dict]:
        conn = _open_db(self.path, readonly=True)
        try:
            rows = conn.execute(
                """SELECT d.ts, d.day, d.disks_json
                   FROM disk_samples d
                   INNER JOIN (
                       SELECT day, MAX(ts) AS max_ts
                       FROM disk_samples
                       GROUP BY day
                       ORDER BY day DESC
                       LIMIT ?
                   ) latest ON d.day = latest.day AND d.ts = latest.max_ts
                   ORDER BY d.day ASC""",
                (max(1, days),),
            ).fetchall()
        finally:
            conn.close()
        return [{'timestamp': r['ts'], 'date': r['day'], 'disks': json.loads(r['disks_json'])} for r in rows]

    def query_recent_disks(self, since: float) -> list[dict]:
        conn = _open_db(self.path, readonly=True)
        try:
            rows = conn.execute(
                'SELECT ts, disks_json FROM disk_samples WHERE ts >= ? ORDER BY ts ASC',
                (since,),
            ).fetchall()
        finally:
            conn.close()
        return [{'timestamp': r['ts'], 'disks': json.loads(r['disks_json'])} for r in rows]


class ControllerDB:
    """Root-owned SQLite WAL database for service memory history and audit logs."""

    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.path = self.directory / CONTROLLER_DB_NAME

    @classmethod
    def exists(cls, directory: Path) -> bool:
        path = Path(directory) / CONTROLLER_DB_NAME
        try:
            return stat.S_ISREG(os.lstat(path).st_mode)
        except OSError:
            return False

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS service_memory (
                ts REAL NOT NULL,
                service_id TEXT NOT NULL,
                memory_bytes INTEGER NOT NULL,
                PRIMARY KEY (ts, service_id)
            );
            CREATE INDEX IF NOT EXISTS idx_service_memory_ts
                ON service_memory(ts);
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                time TEXT NOT NULL,
                uid INTEGER NOT NULL,
                actor TEXT NOT NULL,
                op TEXT NOT NULL,
                target_id TEXT NOT NULL,
                action TEXT NOT NULL,
                ok INTEGER NOT NULL,
                error TEXT NOT NULL,
                detail_json TEXT
            );
        """)
        conn.execute('INSERT OR IGNORE INTO meta(key, value) VALUES (?, ?)', ('schema_version', SCHEMA_VERSION))

    def _import_legacy_if_needed(self, conn: sqlite3.Connection) -> None:
        if conn.execute("SELECT value FROM meta WHERE key = 'jsonl_imported'").fetchone() is not None:
            return
        for path in sorted(self.directory.glob('service-memory-*.jsonl')):
            try:
                text = path.read_text(encoding='utf-8', errors='replace')
            except OSError:
                continue
            for line in text.splitlines():
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                ts = _finite_float(rec.get('timestamp')) if isinstance(rec, dict) else None
                services = rec.get('services') if isinstance(rec, dict) else None
                if ts is not None and isinstance(services, dict):
                    for sid, mem in services.items():
                        val = _finite_int(mem)
                        if val is not None:
                            conn.execute(
                                'INSERT OR IGNORE INTO service_memory(ts, service_id, memory_bytes) VALUES (?,?,?)',
                                (ts, str(sid), val),
                            )
        audit_path = self.directory / 'audit.jsonl'
        if audit_path.is_file():
            try:
                for line in audit_path.read_text(encoding='utf-8', errors='replace').splitlines()[-500:]:
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(rec, dict) and rec.get('time'):
                        self._insert_audit(conn, rec)
            except OSError:
                pass
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('jsonl_imported', ?)", (str(time.time()),))

    @staticmethod
    def _insert_audit(conn: sqlite3.Connection, rec: dict) -> None:
        detail = rec.get('detail')
        conn.execute(
            """INSERT INTO audit_log(time, uid, actor, op, target_id, action, ok, error, detail_json)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                str(rec.get('time') or ''),
                int(rec.get('uid') or 0),
                str(rec.get('actor') or '')[:160],
                str(rec.get('op') or ''),
                str(rec.get('id') or ''),
                str(rec.get('action') or ''),
                1 if rec.get('ok') else 0,
                str(rec.get('error') or '')[:1000],
                json.dumps(detail, ensure_ascii=False, default=str) if detail else None,
            ),
        )

    def append_service_memory(self, ts: float, values: dict[str, int], retention_days: int = 14) -> None:
        if not values:
            return
        conn = _open_db(self.path)
        try:
            with conn:
                self._init_schema(conn)
                self._import_legacy_if_needed(conn)
                conn.executemany(
                    'INSERT OR REPLACE INTO service_memory(ts, service_id, memory_bytes) VALUES (?,?,?)',
                    [(ts, str(sid), int(mem)) for sid, mem in values.items() if _finite_int(mem) is not None],
                )
                cutoff = ts - max(1, retention_days) * 86400
                conn.execute('DELETE FROM service_memory WHERE ts < ?', (cutoff,))
        finally:
            conn.close()

    def query_service_memory(self, limit: int = 1440) -> list[dict]:
        conn = _open_db(self.path, readonly=True)
        try:
            ts_rows = conn.execute(
                'SELECT DISTINCT ts FROM service_memory ORDER BY ts DESC LIMIT ?',
                (max(1, limit),),
            ).fetchall()
            if not ts_rows:
                return []
            min_ts = ts_rows[-1]['ts']
            rows = conn.execute(
                'SELECT ts, service_id, memory_bytes FROM service_memory WHERE ts >= ? ORDER BY ts ASC',
                (min_ts,),
            ).fetchall()
        finally:
            conn.close()
        grouped: dict[float, dict[str, int]] = {}
        for row in rows:
            grouped.setdefault(float(row['ts']), {})[row['service_id']] = int(row['memory_bytes'])
        return [{'timestamp': ts, 'services': services} for ts, services in sorted(grouped.items())][-limit:]

    def append_audit(self, record: dict, keep_rows: int = 2000) -> None:
        conn = _open_db(self.path)
        try:
            with conn:
                self._init_schema(conn)
                self._import_legacy_if_needed(conn)
                self._insert_audit(conn, record)
                conn.execute(
                    'DELETE FROM audit_log WHERE id NOT IN (SELECT id FROM audit_log ORDER BY id DESC LIMIT ?)',
                    (max(50, keep_rows),),
                )
        finally:
            conn.close()

    def query_audit(self, limit: int = 100) -> list[dict]:
        conn = _open_db(self.path, readonly=True)
        try:
            rows = conn.execute(
                'SELECT time, uid, actor, op, target_id, action, ok, error, detail_json '
                'FROM audit_log ORDER BY id DESC LIMIT ?',
                (max(1, limit),),
            ).fetchall()
        finally:
            conn.close()
        result = []
        for row in reversed(rows):
            item: dict[str, object] = {
                'time': row['time'],
                'uid': row['uid'],
                'actor': row['actor'],
                'op': row['op'],
                'id': row['target_id'],
                'action': row['action'],
                'ok': bool(row['ok']),
                'error': row['error'],
            }
            if row['detail_json']:
                try:
                    item['detail'] = json.loads(row['detail_json'])
                except ValueError:
                    pass
            result.append(item)
        return result
