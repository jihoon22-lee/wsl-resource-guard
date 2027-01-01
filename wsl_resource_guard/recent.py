"""Bounded short-term samples and optional incident windows for the owner worker."""
from __future__ import annotations

from collections import deque
import json
from pathlib import Path

from . import atomic
from .safe_read import read_text
from .storage import OwnerHistoryDB
from .timeline import condition_kind

FRAME_BYTES = 32 * 1024
RECENT_COUNT = 121  # ten minutes at the shortest allowed 5s cadence
WINDOW = 120


def compact_frame(record: dict, interval: int) -> str:
    """Allowlist summary fields. No host process list, argv, cgroup or paths."""
    metrics = record['metrics']
    item = {
        'timestamp': record['timestamp'], 'severity': record['severity'], 'cadence': interval,
        'boot_ref': record.get('boot_ref'),
        'events': [{'kind': kind, 'at': record['timestamp']} for kind in record['events']],
        'metrics': {k: metrics.get(k) for k in (
            'mem_available_kib', 'mem_total_kib', 'swap_total_kib', 'swap_free_kib',
            'swap_in_mib_per_minute', 'swap_out_mib_per_minute', 'psi_some_avg60',
            'psi_full_avg60', 'psi_status', 'oom_kills', 'host_status', 'host_memory', 'gpu_summary',
            'vmmem_bytes', 'vmmem_observed_at', 'pressure')},
        'mcp_count': record['mcp_count'], 'mcp_rss_kib': record['mcp_rss_kib'],
        'mcp_groups': record.get('mcp_groups', [])[:16],
        'mcp_process_count': record['mcp_process_count'], 'sessions': [],
        'reasons': [r[:160] for r in record['reasons'][:8]],
        'truncated': False,
    }
    rows = item['sessions']
    for session in record['sessions'][:64]:
        row = {field: session.get(field) for field in (
            'session_id', 'root_pid', 'provider', 'project', 'rss_kib', 'swap_kib',
            'cpu_percent', 'process_count', 'mcp_count', 'mcp_rss_kib')}
        row['project'] = str(row['project'])[:160]
        projects = session.get('projects') or []
        row['projects'] = [{'project': str(p['project'])[:160], 'rss_kib': p['rss_kib']}
                           for p in projects[:12]]
        if len(projects) > 12:
            item['truncated'] = True
        rows.append(row)
    if len(rows) < len(record['sessions']):
        item['truncated'] = True
    while True:
        frame = json.dumps(item, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
        if len(frame.encode()) <= FRAME_BYTES:
            return frame
        if not rows:
            raise ValueError('Oversized resource frame')
        del rows[max(0, len(rows) * 3 // 4):]
        item['truncated'] = True


class RecentSamples:
    """Keep a bounded ring in the guard. Publish a replaceable owner-only view."""

    def __init__(self):
        self.frames = deque(maxlen=RECENT_COUNT)
        self._active = set()
        self._until = 0.0
        self._path = None

    def observe(self, settings, record: dict, conditions: list[dict]) -> None:
        ts = record['timestamp']
        path = settings.state_path
        if self._path != path or (self.frames and ts <= self.frames[-1][0]):
            self.frames.clear()
            self._active.clear()
            self._until = 0.0
            self._path = path
        while self.frames and self.frames[0][0] < ts - 600:
            self.frames.popleft()
        frame = compact_frame(record, settings.interval_seconds)
        self.frames.append((ts, frame))
        atomic.write_text(path / 'recent.json', '[' + ','.join(f for _, f in self.frames) + ']', durable=False)
        active = {c['key'] for c in conditions}
        triggered = any(k not in self._active or condition_kind(k) == 'oom' for k in active)
        self._active = active
        if not settings.incident_samples_enabled:
            self._until = 0.0
            return
        if triggered:
            self._until = ts + WINDOW
        if ts <= self._until:
            batch = [(t, f) for t, f in self.frames if t >= ts - WINDOW] if triggered else [(ts, frame)]
            OwnerHistoryDB(path).append_incident_samples(batch, settings.retention_days)


def read_recent(path: Path, now: float) -> list[dict]:
    try:
        frames = json.loads(read_text(path / 'recent.json', max_bytes=4 * 1024 * 1024))
    except FileNotFoundError:
        return []
    if not isinstance(frames, list) or len(frames) > RECENT_COUNT:
        raise ValueError('Invalid recent sample buffer')
    return [r for r in frames if isinstance(r, dict) and type(r.get('timestamp')) in (int, float)
            and now - 600 <= r['timestamp'] <= now + 1]


def recent_chart(rows: list[dict]) -> list[dict]:
    result = []
    for row in rows:
        ts = row['timestamp']
        gap = bool(result and ts - result[-1]['timestamp'] > 2 * row['cadence'])
        result.append({k: row[k] for k in ('timestamp', 'cadence', 'metrics', 'severity', 'reasons', 'events')}
                      | {'bucket_start': ts, 'bucket_end': ts, 'samples': 1,
                         'gap_before': gap, 'gap_reason': 'interval' if gap else None})
    return result
