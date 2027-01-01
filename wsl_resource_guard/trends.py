"""Continuity-aware growth checks. Process findings are observations only."""
from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
import math
import os

from .processes import ProcessSnapshot, process_start_ticks


def sustained_growth(points: list[tuple[float, float]], minimum: int, ratio: float) -> bool:
    """Require growth across the window, not just a high final reading.

    Compare five equal time spans, rather than assuming a constant cadence.
    Use the endpoints for the configured rise and the floors for persistence.
    """
    if len(points) < 10:
        return False
    start, first = points[0]
    end, last = points[-1]
    span = end - start
    required = max(minimum, first * ratio)
    if span <= 0 or last - first < required:
        return False
    floors = [math.inf] * 5
    for ts, value in points:
        index = min(4, int((ts - start) * 5 / span))
        floors[index] = min(floors[index], value)
    if math.inf in floors or floors[-1] - floors[0] < required * .6:
        return False
    changes = [b - a for a, b in zip(floors, floors[1:])]
    if min(changes) < 0 or sum(change > 0 for change in changes) < 3:
        return False
    # Positive linear trend explaining at least 80% of the variance.
    mean_time = sum(ts - start for ts, _ in points) / len(points)
    mean_value = sum(v for _, v in points) / len(points)
    xx = yy = xy = 0.0
    for ts, value in points:
        x = ts - start - mean_time
        y = value - mean_value
        xx += x * x
        yy += y * y
        xy += x * y
    return xy > 0 and xy * xy >= .8 * xx * yy


def service_growth(records: list[dict], sid: str) -> dict | None:
    """Inspect only the most recent uninterrupted service invocation."""
    if not records:
        return None
    generation = records[-1].get('generations', {}).get(sid)
    points = []
    for row in reversed(records):
        value = row['services'].get(sid)
        ts = row['timestamp']
        if (type(value) not in (int, float) or not 0 <= value < 2**63
                or not math.isfinite(ts) or records[-1]['timestamp'] - ts > 6 * 3600
                or row.get('generations', {}).get(sid) != generation
                or (points and not 0 < points[-1][0] - ts <= 90)):
            break
        points.append((ts, value))
    if len(points) < 180:
        return None
    points.reverse()
    span = points[-1][0] - points[0][0]
    if span < 3 * 3600 or not sustained_growth(points, 512 * 2**20, .30):
        return None
    return {'from_bytes': points[0][1], 'to_bytes': points[-1][1], 'hours': round(span / 3600, 1)}


def _open_fd_count(pid: int, start_ticks: int | None) -> int | None:
    """Read counts only, with a budget and a post-read PID reuse check."""
    if not start_ticks:
        return None
    try:
        count = 0
        with os.scandir(f"/proc/{pid}/fd") as entries:
            for _ in entries:
                count += 1
                if count > 8192:
                    return None
        return count if process_start_ticks(pid) == start_ticks else None
    except OSError:
        return None


@dataclass(slots=True)
class _Point:
    ts: float
    rss_kib: int
    cpu_percent: float | None
    children: int
    started: int
    exited: int
    mcp: int
    mcp_processes: int
    fds: int | None


class ProcessObserver:
    """Owner daemon only. Bound all state and forget it after an observation gap."""

    def __init__(self):
        self._last: float | None = None
        self._samples: dict[str, deque[_Point]] = {}
        self._children: dict[str, set] = {}
        self._parents: dict[tuple, tuple] = {}
        self._detached: dict[tuple, tuple] = {}
        self._result: dict = {}

    def observe(self, snapshot: ProcessSnapshot, now: float, interval: int) -> dict:
        if self._last is not None:
            if now <= self._last or now - self._last > 2 * max(30, interval):
                self.__init__()
            elif now - self._last < 30:
                return self._result
        self._last = now
        sessions = {s.root_pid: s for s in snapshot.sessions[:64] if s.session_id}
        procs = snapshot.processes
        children = defaultdict(set)
        parents = {}
        for pid, root_pid in snapshot.root_for_pid.items():
            if pid == root_pid or root_pid not in sessions or pid not in procs:
                continue
            proc = procs[pid]
            if not proc.start_ticks or proc.state in ('Z', 'X'):
                continue
            key = (pid, proc.start_ticks)
            children[root_pid].add(key)
            parent = procs.get(proc.ppid)
            if parent and parent.start_ticks and len(parents) < 4096:
                parents[key] = (parent.pid, parent.start_ticks)
        mcp = defaultdict(list)
        for group in snapshot.mcp_groups:
            mcp[group.session_root_pid].append(group)
        trends = {}
        next_children = {}
        for i, (pid, session) in enumerate(sessions.items()):
            ident = session.session_id
            current = children[pid]
            previous = self._children.get(ident, current)
            next_children[ident] = current
            fds = _open_fd_count(pid, procs[pid].start_ticks) if i < 12 and pid in procs else None
            point = _Point(now, session.rss_kib, session.cpu_percent, len(current),
                           len(current - previous), len(previous - current), len(mcp[pid]),
                           sum(g.process_count for g in mcp[pid]), fds)
            samples = self._samples.setdefault(ident, deque(maxlen=121))
            samples.append(point)
            while samples and now - samples[0].ts > 3600:
                samples.popleft()
            trends[ident] = self._summarize(samples)
        self._samples = {k: self._samples[k] for k in trends}
        self._children = next_children
        residual = self._residual(snapshot, now)
        self._parents = parents
        self._result = {'observed_at': now, 'sessions': trends, 'residual': residual}
        return self._result

    @staticmethod
    def _summarize(samples: deque[_Point]) -> dict:
        first, last = samples[0], samples[-1]
        findings = []
        if last.ts - first.ts >= 600:
            for key, minimum, ratio in (('rss_kib', 512 * 1024, .30), ('cpu_percent', 25, .5), ('children', 10, .3),
                                        ('mcp', 5, .5), ('mcp_processes', 10, .5), ('fds', 128, .5)):
                # A missing CPU baseline or FD observation starts a new series
                # for this counter without invalidating independent counters.
                points = []
                for p in reversed(samples):
                    value = getattr(p, key)
                    if value is None:
                        break
                    points.append((p.ts, value))
                points.reverse()
                if points and last.ts - points[0][0] >= 600 and sustained_growth(points, minimum, ratio):
                    findings.append(key)
        keys = ('rss_kib', 'cpu_percent', 'children', 'mcp', 'mcp_processes', 'fds')
        return {'since': first.ts, 'samples': len(samples), 'findings': findings,
                'first': {k: getattr(first, k) for k in keys},
                'last': {k: getattr(last, k) for k in keys},
                'started': sum(p.started for p in samples) - first.started,
                'exited': sum(p.exited for p in samples) - first.exited}

    def _residual(self, snapshot: ProcessSnapshot, now: float) -> list[dict]:
        # Only follow formerly attached children whose observed parent disappeared.
        # An unrelated, always-parentless daemon is never an orphan candidate.
        pending = {}
        groups = defaultdict(list)
        for key, (parent_pid, parent_start) in self._parents.items():
            parent = snapshot.processes.get(parent_pid)
            if not parent or parent.start_ticks != parent_start:
                self._detached.setdefault(key, (now, None))
        for key, (since, cpu) in self._detached.items():
            pid, start = key
            proc = snapshot.processes.get(pid)
            if (not proc or proc.cpu_jiffies is None or proc.start_ticks != start or proc.state in ('Z', 'X')
                    or pid in snapshot.root_for_pid or len(pending) >= 4096):
                continue
            if cpu != proc.cpu_jiffies:
                since = now
            pending[key] = (since, proc.cpu_jiffies)
            if now - since >= 600:
                groups[(proc.uid, proc.name)].append(now - since)
        self._detached = pending
        return [{'name': name[:64], 'count': len(ages), 'idle_seconds': int(min(ages))}
                for (_, name), ages in groups.items() if len(ages) >= 3][:16]
