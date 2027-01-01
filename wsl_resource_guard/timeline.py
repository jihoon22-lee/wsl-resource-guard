"""Chart summaries preserve time provenance. No action or process lookup is performed."""
from __future__ import annotations

import json
import math
import sqlite3

from .storage import SEVERITY_RANK, _row_to_history_record


def condition_kind(key: str) -> str:
    cause = key.split('.')[1] if '.' in key else key
    if cause.startswith('psi_'):
        return 'psi'
    if cause.startswith('host_'):
        return 'host'
    return {'oom_kill': 'oom', 'available_ram': 'memory', 'disk': 'disk', 'swap_out': 'swap',
            'session': 'session', 'mcp_total': 'mcp', 'service_leak': 'service'}.get(cause, 'other')


def reason_kind(reason: str) -> str:
    # Old records have no structured condition keys.
    for token, kind in (('OOM', 'oom'), ('디스크', 'disk'), ('Windows', 'host'),
                        ('PSI', 'psi'), ('swap', 'swap'), ('가용 RAM', 'memory'),
                        ('서비스', 'service'), ('MCP', 'mcp'), ('PID', 'session')):
        if token in reason:
            return kind
    return 'other'


def event_summary(rows, previous) -> tuple[list[dict], list[str]]:
    events = {}
    examples = {}
    seen = set()
    for row in rows:
        ts = row['ts']
        signature = (row['events_json'], row['reasons_json'])
        if signature not in seen:
            seen.add(signature)
            kinds = json.loads(row['events_json']) if row['events_json'] else []
            for kind in kinds:
                events.setdefault(kind, {'kind': kind, 'at': ts})
            for reason in json.loads(row['reasons_json'] or '[]'):
                if not isinstance(reason, str):
                    continue
                kind = reason_kind(reason)
                if not kinds or kind in kinds:
                    events.setdefault(kind, {'kind': kind, 'at': ts})
                examples.setdefault(kind, reason)
        if (previous is not None and previous['boot_ref'] == row['boot_ref']
                and previous['oom_kills'] is not None and row['oom_kills'] is not None):
            increase = row['oom_kills'] - previous['oom_kills']
            if increase > 0:
                entry = events.setdefault('oom', {'kind': 'oom', 'at': ts})
                entry['increase'] = entry.get('increase', 0) + increase
        previous = row
    return list(events.values()), list(examples.values())


def _bucket(rows, previous, gap, step):
    first, last = rows[0], rows[-1]
    rec = _row_to_history_record(last)
    events, reasons = event_summary(rows, previous)
    rec.update(bucket_start=first['ts'], bucket_end=last['ts'], samples=len(rows),
               cadence=last['cadence'] or 60, gap_before=bool(gap), gap_reason=gap, events=events)
    if not step:
        return rec
    worst = max(rows, key=lambda r: SEVERITY_RANK.get(r['severity'], 1))
    rec['severity'] = worst['severity']
    rec['observations'] = json.loads(worst['observations_json'])
    rec['reasons'] = list(dict.fromkeys([*json.loads(worst['reasons_json']), *reasons]))
    metrics = rec['metrics']
    bounds = {}
    # A bucket label represents the last sample. Every extreme retains its
    # own time, including a swap high calculated on paired total/free values.
    for key in ('mem_available_kib', 'swap_used_kib', 'psi_some_avg60', 'psi_full_avg60',
                'swap_in_mib_per_minute', 'swap_out_mib_per_minute', 'host_avail_bytes',
                'host_commit_percent', 'gpu_util'):
        values = [r[key] for r in rows if r[key] is not None]
        if not values:
            continue
        low, high = min(values), max(values)
        first_low = next(r for r in rows if r[key] == low)
        first_high = next(r for r in rows if r[key] == high)
        bounds[key] = {'min': low, 'max': high, 'min_at': first_low['ts'], 'max_at': first_high['ts']}
        if key == 'mem_available_kib':
            metrics[key] = low
        elif key.startswith('psi_') or key.startswith('swap_'):
            metrics[key] = high
        if key == 'swap_used_kib':
            for field in ('swap_free_kib', 'swap_total_kib'):
                metrics[field] = first_high[field]
    statuses = {r['psi_status'] or 'legacy' for r in rows}
    if len(statuses) > 1:
        metrics['psi_status'] = ('partial' if 'psi_some_avg60' in bounds or 'psi_full_avg60' in bounds
                                 else 'error' if 'error' in statuses else 'missing')
    rec['bounds'] = bounds
    return rec


def chart_rows(conn: sqlite3.Connection, since: float, step: int) -> list[dict]:
    """Stream in index order and split even within an hour on a collection gap."""
    from .history import _Budget
    columns = {r[1] for r in conn.execute('PRAGMA table_info(resource_samples)')}
    extra = ', '.join(key if key in columns else 'NULL AS ' + key
                      for key in ('cadence', 'boot_ref', 'events_json', 'host_commit_peak', 'commit_source', 'host_status'))
    # Leave per-process JSON on disk. Convert once for constant-time repeated
    # field access within a bucket (sqlite3.Row scans column names linearly).
    sql = f"""SELECT ts, severity, reasons_json, observations_json, mem_total_kib, mem_available_kib,
                     swap_total_kib, swap_free_kib, psi_some_avg60, psi_full_avg60, psi_status,
                     swap_in_mib_per_minute, swap_out_mib_per_minute, oom_kills,
                     vmmem_bytes, vmmem_observed_at, host_avail_bytes, host_total_bytes, host_commit_used,
                     host_commit_limit, host_observed_at, gpu_used_bytes, gpu_total_bytes, gpu_util,
                     gpu_observed_at, cpu_psi_some, io_psi_some,
                     MAX(0,swap_total_kib - swap_free_kib) AS swap_used_kib,
                     100.0 * host_commit_used / NULLIF(host_commit_limit,0) AS host_commit_percent,
                     {extra} FROM resource_samples"""
    previous = conn.execute(sql + ' WHERE ts < ? ORDER BY ts DESC LIMIT 1', (since,)).fetchone()
    source = conn.execute(sql + ' WHERE ts >= ? ORDER BY ts', (since,))
    source.row_factory = None
    fields = tuple(col[0] for col in source.description)
    result = []
    budget = _Budget()
    group = []
    gap = None

    def finish():
        item = _bucket(group, previous, gap, step)
        budget.keep(len(result), item)
        result.append(item)

    for raw in source:
        row = dict(zip(fields, raw))
        ts = row['ts']
        if not math.isfinite(ts):
            continue
        prior = group[-1] if group else previous
        interrupted = None
        if prior is not None:
            if prior['boot_ref'] and row['boot_ref'] and prior['boot_ref'] != row['boot_ref']:
                interrupted = 'boot'
            elif ts - prior['ts'] > 2 * max(prior['cadence'] or 60, row['cadence'] or 60):
                interrupted = 'interval'
        if group and (not step or interrupted or ts // step != group[0]['ts'] // step):
            finish()
            previous = group[-1]
            group = []
        if not group:
            gap = interrupted
        group.append(row)
    if group:
        finish()
    return result
