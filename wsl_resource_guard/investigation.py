"""Bounded read-only drilldown for the owner worker. All times are epoch seconds."""
from __future__ import annotations

from collections import defaultdict
import json
import math
from pathlib import Path
import sqlite3
import time

from .history import _check_result
from .recent import read_recent, WINDOW
from .storage import OwnerHistoryDB, _open_db, _PROJECT_SAMPLES_SQL, _row_to_history_record, unpack_groups

DETAIL_LIMIT = 100


def validate_detail(args: dict) -> dict:
    """The controller and owner both enforce the same path-free contract."""
    if not isinstance(args, dict) or set(args) not in ({'at'}, {'start', 'end'}):
        raise ValueError('시점 또는 시작·종료 시각을 지정하세요.')
    for value in args.values():
        if type(value) not in (float, int) or not 0 <= value < 253402300800 or not math.isfinite(value):
            raise ValueError('잘못된 이력 시각입니다.')
    if 'start' in args and not 0 < args['end'] - args['start'] <= 14 * 86400:
        raise ValueError('조회 구간은 최대 14일입니다.')
    return args


def _range(conn: sqlite3.Connection, start: float, end: float, tables: set[str]) -> dict:
    # Use complete hours only. Query partial edge hours by exact timestamp,
    # including a sample exactly at the selected end.
    # The oldest retained hour may have lost some raw rows to retention.
    earliest = conn.execute('SELECT MIN(ts) FROM resource_samples').fetchone()[0]
    left = math.ceil(max(start, earliest or 0) / 3600)
    right = int(end // 3600)
    raw = 'SELECT session_key, rss_kib, rss_kib, (rss_kib IS NOT NULL), ts, ts FROM session_samples'
    if left < right and 'session_hours' in tables and conn.execute(
        "SELECT 1 FROM meta WHERE key='session_hours'"
    ).fetchone():
        source = f"""{raw} WHERE ts>=? AND ts<?
                    UNION ALL SELECT session_key, sum_rss_kib, peak_rss_kib, samples, first_seen, last_seen
                        FROM session_hours WHERE hour>=? AND hour<?
                    UNION ALL {raw} WHERE ts>=? AND ts<=?"""
        params = (start, left * 3600, left, right, right * 3600, end)
    else:
        source = raw + ' WHERE ts>=? AND ts<=?'
        params = (start, end)
    # Find the earliest winning hour (or raw edge observation) before
    # looking up the exact peak via the existing session_key/ts index.
    rows = conn.execute(f"""
        WITH points(k, total, peak, n, first, last) AS ({source}),
        windows AS (
            SELECT *, FIRST_VALUE(first) OVER (PARTITION BY k ORDER BY peak DESC, first) AS peak_start
            FROM points
        ),
        ranked AS (
            SELECT k, MIN(first) AS first_seen, MAX(last) AS last_seen,
                   SUM(n) AS samples, SUM(total)*1.0/NULLIF(SUM(n),0) AS mean_rss_kib,
                   MAX(peak) AS peak_rss_kib, MIN(peak_start) AS peak_start
            FROM windows GROUP BY k ORDER BY peak_rss_kib DESC, k LIMIT ?
        )
        SELECT r.k, r.first_seen, r.last_seen, r.samples, r.mean_rss_kib, r.peak_rss_kib,
               s.root_pid, s.provider, s.project,
               (SELECT ts FROM session_samples p WHERE p.session_key=r.k
                    AND p.ts BETWEEN r.peak_start AND r.last_seen AND p.rss_kib=r.peak_rss_kib
                    ORDER BY ts LIMIT 1) AS peak_at
        FROM ranked r JOIN session_samples s ON s.ts=r.last_seen AND s.session_key=r.k
        ORDER BY peak_rss_kib DESC, k
    """, (*params, DETAIL_LIMIT + 1)).fetchall()
    items = []
    for row in rows[:DETAIL_LIMIT]:
        item = dict(row)
        key = item.pop('k')
        item['identity_quality'] = _quality(key)
        item['duration_seconds'] = item['last_seen'] - item['first_seen']
        items.append(item)
    return {'mode': 'range', 'start': start, 'end': end, 'sessions': items,
            'truncated': len(rows) > DETAIL_LIMIT, 'source': 'history',
            'samples': conn.execute('SELECT COUNT(*) FROM resource_samples WHERE ts BETWEEN ? AND ?',
                                    (start, end)).fetchone()[0]}


def _quality(key: str) -> str:
    return 'verified' if key.startswith('id:') else 'unknown' if key.startswith('unverified:') else 'legacy'


def _from_db(conn: sqlite3.Connection, ts: float) -> dict:
    row = conn.execute('SELECT * FROM resource_samples WHERE ts=?', (ts,)).fetchone()
    frame = _row_to_history_record(row)
    frame['boot_ref'] = row['boot_ref'] if 'boot_ref' in row.keys() else None
    frame['cadence'] = (row['cadence'] if 'cadence' in row.keys() else None) or 60
    for field in ('mcp_rss_kib', 'mcp_count', 'mcp_process_count'):
        frame[field] = row[field]
    frame['mcp_groups'] = unpack_groups(row['mcp_groups_json']) if 'mcp_groups_json' in row.keys() else None
    found = conn.execute('SELECT * FROM session_samples WHERE ts=? ORDER BY rss_kib DESC, session_key LIMIT ?',
                         (ts, DETAIL_LIMIT + 1)).fetchall()
    frame['sessions'] = []
    frame['truncated'] = len(found) > DETAIL_LIMIT
    if frame['truncated']:
        # A project can be the largest user even if each of its sessions
        # falls below the session list cutoff.
        frame['project_totals'] = {name: value for _, name, value in conn.execute(
            _PROJECT_SAMPLES_SQL.format(when='s.ts=?') + ' ORDER BY usage DESC, name LIMIT ?',
            (ts, DETAIL_LIMIT + 1))}
    for entry in found[:DETAIL_LIMIT]:
        item = dict(entry)
        item['projects'] = json.loads(item.pop('projects_json'))
        frame['sessions'].append(item)
    return frame


def _key(session: dict) -> str:
    return session.get('session_key') or ('id:' + session['session_id'] if session.get('session_id') else 'unverified:')


def project_totals(frame: dict) -> dict[str, int]:
    if 'project_totals' in frame:
        return frame['project_totals']
    projects = defaultdict(int)
    for entry in frame['sessions']:
        for part in entry.get('projects') or [entry]:
            if isinstance(part.get('rss_kib'), int):
                projects[part.get('project') or '(unknown)'] += part['rss_kib']
    return dict(projects)


def _moment(conn: sqlite3.Connection | None, at: float, tables: set[str], recent: list[dict]) -> dict:
    """Use real timestamps from all sources. Never synthesize a sample in a gap."""
    live = {r['timestamp']: r for r in recent}
    sources = dict.fromkeys(live, 'recent')
    if conn is not None:
        # Two samples on either side suffice to find the nearest and its neighbors.
        for table, name in (('incident_samples', 'incident'), ('resource_samples', 'history')):
            if table in tables:
                for order in ('<= ? ORDER BY ts DESC', '> ? ORDER BY ts ASC'):
                    for row in conn.execute(f'SELECT ts FROM {table} WHERE ts {order} LIMIT 2', (at,)):
                        sources[row['ts']] = name

    def fetch(ts: float) -> dict:
        if sources[ts] == 'recent':
            return live[ts]
        if sources[ts] == 'incident':
            return json.loads(conn.execute('SELECT frame FROM incident_samples WHERE ts=?', (ts,)).fetchone()[0])
        return _from_db(conn, ts)

    if not sources:
        return {'mode': 'moment', 'status': 'unavailable', 'requested_at': at}
    ts = min(sources, key=lambda t: (abs(t - at), t))
    frame = fetch(ts)
    if abs(ts - at) > frame['cadence']:
        return {'mode': 'moment', 'status': 'gap', 'requested_at': at,
                'previous_at': max((t for t in sources if t < at), default=None),
                'next_at': min((t for t in sources if t > at), default=None)}
    previous_at = max((t for t in sources if t < ts), default=None)
    next_at = min((t for t in sources if t > ts), default=None)
    previous = fetch(previous_at) if previous_at is not None else None
    if previous and (ts - previous_at > 2 * max(frame['cadence'], previous['cadence'])
                     or (frame.get('boot_ref') and previous.get('boot_ref')
                         and frame['boot_ref'] != previous['boot_ref'])):
        previous = None
    prior = {_key(r): r.get('rss_kib') for r in previous['sessions']} if previous else {}
    sessions = []
    for row in frame['sessions']:
        key = _key(row)
        item = {k: row.get(k) for k in ('provider', 'project', 'root_pid', 'rss_kib', 'swap_kib',
                                        'cpu_percent', 'process_count', 'mcp_count', 'mcp_rss_kib')}
        item['identity_quality'] = _quality(key)
        item['delta_rss_kib'] = (item['rss_kib'] - prior[key] if key.startswith('id:')
                                 and prior.get(key) is not None and item['rss_kib'] is not None else None)
        sessions.append(item)
    prev_projects = (project_totals(previous) if previous and
                     ('project_totals' in previous or not previous.get('truncated')) else {})
    known_totals = 'project_totals' in frame or not frame.get('truncated')
    projects = [{'project': project, 'rss_kib': rss,
                 'delta_rss_kib': rss - prev_projects[project] if project in prev_projects and known_totals else None}
                for project, rss in sorted(project_totals(frame).items(), key=lambda kv: -kv[1])]
    nearby = []
    if 'incident_samples' in tables:
        nearby = [r[0] for r in conn.execute(
            'SELECT ts FROM incident_samples WHERE ts BETWEEN ? AND ? ORDER BY ts LIMIT 121',
            (ts - WINDOW, ts + WINDOW))]
    return {'mode': 'moment', 'status': 'ok', 'requested_at': at, 'timestamp': ts, 'source': sources[ts],
            'previous_at': previous_at, 'next_at': next_at, 'captures': nearby,
            'metrics': frame['metrics'], 'severity': frame['severity'], 'reasons': frame['reasons'],
            'sessions': sessions, 'projects': projects[:DETAIL_LIMIT],
            'mcp_groups': frame.get('mcp_groups'), 'mcp_count': frame.get('mcp_count'),
            'mcp_rss_kib': frame.get('mcp_rss_kib'), 'mcp_process_count': frame.get('mcp_process_count'),
            'truncated': bool(frame.get('truncated') or len(projects) > DETAIL_LIMIT)}


def history_detail(state_path: Path, args: dict) -> dict:
    args = validate_detail(args)
    now = time.time()
    recent = read_recent(state_path, now) if args.get('at', 0) >= now - 601 else []
    if not OwnerHistoryDB.exists(state_path):
        if 'at' in args:
            return _check_result(_moment(None, args['at'], set(), recent))
        return {'mode': 'range', 'status': 'unavailable', 'sessions': []}
    conn = _open_db(OwnerHistoryDB(state_path).path, readonly=True)
    try:
        conn.execute('BEGIN')
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'at' in args:
            result = _moment(conn, args['at'], tables, recent)
        else:
            result = _range(conn, args['start'], args['end'], tables)
    finally:
        conn.close()
    return _check_result(result)
