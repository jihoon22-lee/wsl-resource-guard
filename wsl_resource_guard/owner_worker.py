"""Fixed read operations executed after dropping all root credentials.

This module is launched from the controller's trusted installation, never from
an owner's CLI copy. Inputs name operations and bounded values, never paths.
"""
from __future__ import annotations
from dataclasses import asdict
import json
import os
from pathlib import Path
import selectors
import struct
import subprocess
import threading
import time

from .safe_read import read_text

MAX_REQUEST = 16384
MAX_OUTPUT = 16 * 1024 * 1024
TIMEOUT = 20
LOG_TAILS = {'opencode-web.service': [('[OpenCode stdout]', '.local/state/opencode-web.log')]}
MAX_LOG_LINES = 2000


def weekly_status(value):
    if not isinstance(value, dict):
        return {}
    result = {}
    if isinstance(value.get('slot'), str):
        result['slot'] = value['slot'][:100]
    if isinstance(value.get('sent_at'), (int, float)) and not isinstance(value.get('sent_at'), bool):
        result['sent_at'] = value['sent_at']
    if isinstance(value.get('results'), dict):
        result['results'] = {channel: detail[:2000] for channel, detail in value['results'].items()
                             if channel in ('gmail', 'discord', 'webhook') and isinstance(detail, str)}
    return result


class OwnerData:
    def __init__(self, home=None):
        self.home = Path(home) if home is not None else Path.home()
        self._history_lock = threading.Lock()
        self._history_cache = {}
        self._alerts_cache = None
        self._alerts_at = 0
        self._disk_lock = threading.Lock()
        self._disk_history_at = 0
        self._disk_history_cache = []

    def context(self):
        from .daemon import load_state
        from .notifications import Notifier
        settings = self._owner_settings()
        values = asdict(settings)
        values['config_path'] = str(settings.config_path)
        values['secrets_path'] = str(settings.secrets_path)
        state = load_state(settings.state_path / 'state.json')
        from .delivery import merge_delivery_summary
        try:
            state = merge_delivery_summary(state, settings.state_path)
        except (OSError, ValueError, AttributeError, KeyError, TypeError):
            state['last_channel_errors'] = {'delivery': '전달 기록을 읽지 못했습니다.'}
        return {'settings': values, 'state': state,
                'channels': Notifier(settings).channel_status()}

    def _owner_home(self) -> Path:
        return self.home

    def _owner_settings(self):
        from .config import load_daemon_settings
        settings = load_daemon_settings(self.home / '.config/wsl-resource-guard/config.toml')
        def absolute(raw):
            path = Path(raw)
            if raw == '~':
                return str(self.home)
            if raw.startswith('~/'):
                path = self.home / raw[2:]
            elif not path.is_absolute():
                path = self.home / path
            return str(path.absolute())
        settings.state_dir = absolute(settings.state_dir)
        settings.project_roots = [absolute(root) for root in settings.project_roots]
        if settings.wsl_vhd_path:
            settings.wsl_vhd_path = absolute(settings.wsl_vhd_path)
        settings.secrets_path = self.home / '.config/wsl-resource-guard/secrets.json'
        return settings

    def _state_path(self) -> Path:
        return self._owner_settings().state_path

    def history(self, range_key: str = '3h') -> list:
        from .history import HISTORY_RANGES, read_history, read_history_downsampled
        from .storage import OwnerHistoryDB
        if range_key == '10m':
            from .recent import read_recent, recent_chart
            return recent_chart(read_recent(self._state_path(), time.time()))
        if range_key not in HISTORY_RANGES:
            range_key = '3h'
        seconds, bucket = HISTORY_RANGES[range_key]
        with self._history_lock:
            cached = self._history_cache.get(range_key)
            # An empty history is a valid answer and is cached too.
            if cached is not None and time.monotonic() - cached[0] < 60:
                return cached[1]
        # Reading and parsing JSONL happens outside the lock (O5); only cache
        # access is synchronized. Each range keeps its own entry, so clients
        # viewing different ranges do not evict each other.
        since = time.time() - seconds
        path = self._state_path()
        if OwnerHistoryDB.exists(path):
            result = OwnerHistoryDB(path).query_chart(since, bucket)
        elif bucket:
            result = read_history_downsampled(path, since, bucket)
        else:
            result = read_history(path, since, limit=1800)
        with self._history_lock:
            self._history_cache[range_key] = (time.monotonic(), result)
        return result

    def attribution(self, range_key: str = '3h') -> dict:
        from .history import HISTORY_RANGES, memory_attribution
        if range_key == '10m':
            from .investigation import project_totals
            from .recent import read_recent
            frames = read_recent(self._state_path(), time.time())
            rows = [{'timestamp': r['timestamp'], 'projects': project_totals(r)}
                    for r in frames if not r.get('truncated')]
            peaks = {}
            for row in rows:
                for name, rss in row['projects'].items():
                    peaks[name] = max(peaks.get(name, 0), rss)
            keys = sorted(peaks, key=peaks.get, reverse=True)[:7]
            if len(peaks) > len(keys):
                for row in rows:
                    projects = row['projects']
                    projects['기타'] = sum(projects.pop(k) for k in list(projects) if k not in keys)
                keys.append('기타')
            return {'keys': keys, 'rows': rows}
        if range_key not in HISTORY_RANGES:
            range_key = '3h'
        seconds, bucket = HISTORY_RANGES[range_key]
        key = 'attribution:' + range_key
        with self._history_lock:
            cached = self._history_cache.get(key)
            if cached is not None and time.monotonic() - cached[0] < 60:
                return cached[1]
        result = memory_attribution(self._state_path(), time.time() - seconds, bucket)
        with self._history_lock:
            self._history_cache[key] = (time.monotonic(), result)
        return result

    def session_history(self, days: int = 7) -> list:
        from .history import session_history
        with self._history_lock:
            cached = self._history_cache.get('sessions')
            if cached is not None and time.monotonic() - cached[0] < 120:
                return cached[1]
        result = session_history(self._state_path(), time.time() - days * 86400, limit=300)[:300]
        with self._history_lock:
            self._history_cache['sessions'] = (time.monotonic(), result)
        return result

    def simulate(self, changes: dict | None = None, days: int = 14) -> dict:
        from .simulator import simulate_alert_policy
        settings = self._owner_settings()
        return simulate_alert_policy(settings.state_path, settings, changes or {}, days=days)

    def alert_episodes(self, gap_seconds: int = 1800) -> dict:
        """Episodes plus a 7-day per-cause rollup for the alerts view (C4)."""
        with self._history_lock:
            if self._alerts_cache is not None and time.monotonic() - self._alerts_at < 300:
                return self._alerts_cache
        from .history import alert_episodes, iter_history, reason_summary_7d
        settings = self._owner_settings()
        since = time.time() - settings.retention_days * 86400
        records = iter_history(settings.state_path, since,
                               fields=('timestamp', 'severity', 'reasons'))
        episodes = alert_episodes(records, gap_seconds)
        result = {'episodes': episodes,
                  'reasons_7d': reason_summary_7d(episodes)}
        with self._history_lock:
            self._alerts_cache = result
            self._alerts_at = time.monotonic()
        return result

    def disks(self, force: bool = False) -> dict:
        from .daemon import load_state
        from .disks import (daily_disk_records, disk_insights, disk_limit_lines, disk_limits,
                            read_disks, disk_severity, recent_disk_records)
        settings = self._owner_settings()
        state_path = settings.state_path
        state = load_state(state_path / 'state.json')
        previous = (state.get('metrics') or {}).get('disks', [])
        from .hostbridge import detected_vhd_path
        vhd_path = settings.wsl_vhd_path or detected_vhd_path((state.get('metrics') or {}).get('host'))
        rows = read_disks(settings.disk_drives, vhd_path, previous,
                          interval=settings.disk_refresh_seconds, force=force)
        for row in rows:
            row['severity'] = (disk_severity(row, *disk_limits(settings, row['id']))
                               if row['kind'] == 'windows' else 'not-monitored')
        with self._disk_lock:
            now = time.monotonic()
            if not self._disk_history_at or now - self._disk_history_at >= (5 if force else 60):
                history = daily_disk_records(state_path, settings.retention_days)
                self._disk_history_cache, self._disk_history_at = history, now
            recent = recent_disk_records(state_path) + [
                {'timestamp': time.time(), 'disks': rows}]
            insights = disk_insights(rows, self._disk_history_cache,
                                     settings.warning_disk_free_percent,
                                     settings.critical_disk_free_percent,
                                     recent=recent,
                                     limits={row['id']: disk_limits(settings, row['id']) for row in rows
                                             if row['kind'] == 'windows'})
            for row in rows:
                if row['id'] in insights:
                    row['insight'] = insights[row['id']]
            return {'disks': rows, 'history': self._disk_history_cache, 'updated_at': time.time(),
                    'sample_interval_seconds': settings.disk_refresh_seconds,
                    'thresholds': {'warning_free_percent': settings.warning_disk_free_percent,
                                   'critical_free_percent': settings.critical_disk_free_percent},
                    'threshold_lines': disk_limit_lines(settings)}

    def settings_info(self) -> dict:
        """Read-only configuration and diagnostics for the dashboard (N4).

        Never include secret values — only enabled/configured flags.
        """
        from .build_info import WEB_PACKAGE, compare_stamps, read_stamp
        from .config import CONFIG_GROUPS, CONFIG_RULES, Settings
        from .daemon import load_state
        from .notifications import Notifier
        home = self._owner_home()
        settings = self._owner_settings()
        state_path = settings.state_path
        state = load_state(state_path / 'state.json')
        from .delivery import merge_delivery_summary
        try:
            state = merge_delivery_summary(state, state_path)
        except (OSError, ValueError, AttributeError, KeyError, TypeError):
            state['last_channel_errors'] = {'delivery': '전달 기록을 읽지 못했습니다.'}
        cli_stamp = read_stamp(home / '.local/lib/wsl-resource-guard/wsl_resource_guard')
        web_stamp = read_stamp(WEB_PACKAGE)
        level, detail = compare_stamps(cli_stamp, web_stamp, WEB_PACKAGE.is_dir())
        numeric = ('int', 'float')
        defaults = Settings()
        group_of = {key: title for title, keys in CONFIG_GROUPS for key in keys}
        from .config import DISK_LIMIT_KEYS, is_web_editable
        rules = [
            {'key': key, 'value': getattr(settings, key, None), 'kind': kind,
             'editable': is_web_editable(key),
             # Ranges apply to numeric rules only; a 0 minimum is meaningful.
             'min': low if kind in numeric else None,
             'max': high if kind in numeric else None,
             'description': description,
             # Group title orders the panels; default marks changed values.
             'group': group_of.get(key, '기타'),
             'default': getattr(defaults, key, None)}
            for key, (kind, low, high, description) in CONFIG_RULES.items()
        ]
        return {
            'config_path': str(settings.config_path),
            'load_warnings': list(settings.load_warnings),
            'groups': [title for title, _ in CONFIG_GROUPS],
            'rules': rules,
            'disk_drives': list(settings.disk_drives),
            'disk_thresholds': {drive: dict(limits) for drive, limits in settings.disk_thresholds.items()},
            'disk_limit_keys': {k: list(v) for k, v in DISK_LIMIT_KEYS.items()},
            'wsl_vhd_path': settings.wsl_vhd_path,
            'project_roots': list(settings.project_roots),
            'channels': Notifier(settings).channel_status(),
            'channel_errors': (state.get('last_channel_errors')
                               if isinstance(state.get('last_channel_errors'), dict) else {}),
            'config_request': {},  # Root controller merges the trusted request status.
            'interval_seconds': settings.interval_seconds,
            'daemon_updated_at': state.get('updated_at'),
            'weekly_report': weekly_status(load_state(state_path / 'weekly-report.json')),
            'code_copies': {'level': level, 'detail': detail,
                            'cli_commit': (cli_stamp or {}).get('commit'),
                            'web_commit': (web_stamp or {}).get('commit'),
                            'cli_dirty': bool((cli_stamp or {}).get('dirty')),
                            'web_dirty': bool((web_stamp or {}).get('dirty'))},
        }


def dispatch(operation: str, args: dict, reader=None):
    allowed = {'context', 'history', 'history-detail', 'attribution', 'session-history', 'alerts',
               'disks', 'settings', 'config-result', 'gone-endpoints', 'logs',
               'incidents', 'task-metadata', 'paseo-health', 'simulate'}
    if operation not in allowed or not isinstance(args, dict):
        raise ValueError('Unsupported owner read operation')
    reader = reader or OwnerData()
    if operation == 'simulate':
        changes = args.get('changes')
        if changes is not None and (not isinstance(changes, dict) or len(changes) > 64):
            raise ValueError('Invalid simulation changes')
        days = args.get('days', 14)
        if type(days) is not int or not 1 <= days <= 90:
            raise ValueError('Invalid simulation days')
        return reader.simulate(changes, days=days)
    if operation == 'paseo-health':
        if args:
            raise ValueError('Paseo probe accepts no paths, hosts or commands')
        from .paseo import probe
        return probe(reader.home)
    if operation == 'context':
        return reader.context()
    if operation == 'history-detail':
        from .investigation import history_detail
        return history_detail(reader._state_path(), args)
    if operation in ('history', 'attribution'):
        from .history import HISTORY_RANGES
        key = args.get('range', '3h')
        if key not in HISTORY_RANGES:
            raise ValueError('Invalid history range')
        return getattr(reader, operation)(key)
    if operation == 'session-history':
        return reader.session_history()
    if operation == 'alerts':
        return reader.alert_episodes()
    if operation == 'incidents':
        from .incidents import read_store, IDENTIFIER
        from .delivery import read_json
        store = read_store(reader._state_path() / 'incidents.json')
        store['damaged'] = len(store.pop('damaged_rows', []))
        identifier = args.get('id')
        if identifier is None:
            return store
        if not IDENTIFIER.fullmatch(str(identifier)):
            raise ValueError('Invalid incident identity')
        store['incidents'] = [row for row in store['incidents'] if row['id'] == identifier]
        try:
            deliveries = read_json(reader._state_path() / 'delivery.json', {'events': {}})
            for row in store['incidents']:
                row['delivery'] = deliveries.get('events', {}).get(row['id'], {})
        except (OSError, ValueError, AttributeError):
            store['delivery_unavailable'] = True
        return store
    if operation == 'task-metadata':
        from .identity import task_metadata
        pids = args.get('pids')
        if not isinstance(pids, list):
            raise ValueError('Invalid process list')
        return task_metadata(reader.home, pids)
    if operation == 'disks':
        return reader.disks(force=args.get('force') is True)
    if operation == 'settings':
        return reader.settings_info()
    if operation == 'config-result':
        # Missing means not handled yet; malformed/unreadable is an explicit
        # status failure, never an empty result that hides a broken hand-off.
        try:
            return json.loads(read_text(reader._state_path() / 'config-request-result.json', max_bytes=16384))
        except FileNotFoundError:
            return {}
    if operation == 'gone-endpoints':
        from .webpush import gone_endpoints
        return sorted(gone_endpoints(reader._state_path()))
    target, lines = args.get('target'), args.get('lines', 80)
    if target not in LOG_TAILS or type(lines) is not int or not 1 <= lines <= MAX_LOG_LINES:
        raise ValueError('Invalid log target')
    chunks = []
    for label, relative in LOG_TAILS[target]:
        try:
            text = read_text(reader.home / relative, max_bytes=64000, errors='replace', tail=True)
        except OSError as exc:
            chunks.append(f'{label}\n[보조 로그 읽기 실패: {type(exc).__name__}]')
            continue
        chunks.append(label + '\n' + '\n'.join(text.splitlines()[-lines:]))
    return '\n\n'.join(chunks)


def _trusted(path: Path):
    """Root may execute only code and interpreter below root-owned directories."""
    for item in (path, *path.parents):
        info = item.stat()
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise PermissionError('Owner worker installation is not root-owned and immutable')


def _launch_spec(owner, entry: str) -> tuple[list[str], dict]:
    """Validate installation trust and return (argv, popen_kwargs) with dropped credentials."""
    root = Path(__file__).resolve().parents[1]
    executable = Path('/usr/bin/python3').resolve()
    credentials = {}
    if os.geteuid() == 0:
        if owner.pw_uid == 0:
            raise PermissionError('Resource Guard owner must be unprivileged')
        _trusted(root)
        package = Path(__file__).resolve().parent
        _trusted(package)
        for module in package.rglob('*'):
            _trusted(module.resolve())
        _trusted(executable)
        credentials = {'user': owner.pw_uid, 'group': owner.pw_gid, 'extra_groups': ()}
    elif os.geteuid() != owner.pw_uid:
        raise PermissionError('Owner credentials unavailable')
    script = f'import sys;sys.path.insert(0, {repr(str(root))});from wsl_resource_guard.owner_worker import {entry};{entry}()'
    kwargs = {
        'stdin': subprocess.PIPE,
        'stdout': subprocess.PIPE,
        'stderr': subprocess.DEVNULL,
        'cwd': '/',
        'env': {'HOME': owner.pw_dir, 'USER': owner.pw_name, 'LOGNAME': owner.pw_name,
                'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'},
        'shell': False,
        'close_fds': True,
        **credentials,
    }
    return [str(executable), '-I', '-c', script], kwargs


def _read_exact(fd: int, size: int, deadline: float) -> bytes:
    buf = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        while len(buf) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                raise TimeoutError('Owner read timed out')
            chunk = os.read(fd, min(65536, size - len(buf)))
            if not chunk:
                raise EOFError('Owner worker closed stream')
            buf.extend(chunk)
    return bytes(buf)


class ResidentOwnerWorker:
    """Long-lived, credential-dropped owner worker.

    Avoids spawning a new Python interpreter and walking the package tree on
    every 3-second SSE poll, while preserving the exact privilege boundary and
    automatically respawning on crash or timeout.
    """

    def __init__(self, owner):
        self.owner = owner
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None

    def _spawn(self) -> subprocess.Popen:
        argv, kwargs = _launch_spec(self.owner, 'serve')
        return subprocess.Popen(argv, **kwargs)

    def _reset(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None:
            for stream in (proc.stdin, proc.stdout):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                pass

    def close(self) -> None:
        with self._lock:
            self._reset()

    def call(self, operation: str, args: dict | None = None):
        payload = json.dumps({'op': operation, 'args': args or {}}).encode()
        if len(payload) > MAX_REQUEST:
            raise ValueError('Owner read request exceeds limit')
        frame = struct.pack('>I', len(payload)) + payload
        with self._lock:
            last_error: Exception | None = None
            for attempt in range(2):
                if self._proc is None or self._proc.poll() is not None:
                    self._reset()
                    self._proc = self._spawn()
                proc = self._proc
                deadline = time.monotonic() + TIMEOUT
                try:
                    assert proc.stdin is not None and proc.stdout is not None
                    proc.stdin.write(frame)
                    proc.stdin.flush()
                    header = _read_exact(proc.stdout.fileno(), 4, deadline)
                    (length,) = struct.unpack('>I', header)
                    if length > MAX_OUTPUT:
                        self._reset()
                        raise ValueError('Owner read output exceeds limit')
                    body = _read_exact(proc.stdout.fileno(), length, deadline)
                    reply = json.loads(body)
                    if not isinstance(reply, dict):
                        raise ValueError('Invalid owner worker reply')
                    if not reply.get('ok'):
                        err_type = reply.get('type', 'OSError')
                        message = str(reply.get('error') or 'Owner read failed')
                        if err_type == 'ValueError':
                            raise ValueError(message)
                        raise OSError(message)
                    return reply['data']
                except (BrokenPipeError, EOFError) as exc:
                    self._reset()
                    last_error = exc
                    if attempt == 0:
                        continue
                    raise OSError('Owner read failed') from None
                except TimeoutError:
                    self._reset()
                    raise
                except Exception:
                    if proc.poll() is not None:
                        self._reset()
                    raise
            raise OSError(f'Owner read failed: {last_error}')


def call_owner(owner, operation: str, args: dict | None = None):
    """Spawn with credentials dropped *before* Python starts or files are opened."""
    payload = json.dumps({'op': operation, 'args': args or {}}).encode()
    if len(payload) > MAX_REQUEST:
        raise ValueError('Owner read request exceeds limit')
    argv, kwargs = _launch_spec(owner, 'main')
    with subprocess.Popen(argv, **kwargs) as child:
        try:
            child.stdin.write(payload)
            child.stdin.close()
            data = bytearray()
            deadline = time.monotonic() + TIMEOUT
            with selectors.DefaultSelector() as selector:
                selector.register(child.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise TimeoutError('Owner read timed out')
                    chunk = os.read(child.stdout.fileno(), 65536)
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > MAX_OUTPUT:
                        raise ValueError('Owner read output exceeds limit')
            child.wait(timeout=max(0.01, deadline - time.monotonic()))
            if child.returncode:
                raise OSError('Owner read failed')
            return json.loads(data)
        except BaseException:
            child.kill()
            child.wait()
            raise


def serve():
    """Persistent framed JSON-RPC loop running inside the unprivileged owner worker."""
    import resource
    import sys
    # Generous virtual address space to accommodate V8 (paseo-health) + SQLite mmap;
    # memory usage stays bounded by fixed caches and MAX_OUTPUT.
    resource.setrlimit(resource.RLIMIT_AS, (2048 * 1024 * 1024, 2048 * 1024 * 1024))
    reader = OwnerData()
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    while True:
        header = stdin.read(4)
        if not header or len(header) < 4:
            break
        (length,) = struct.unpack('>I', header)
        if length == 0 or length > MAX_REQUEST:
            break
        raw = stdin.read(length)
        if len(raw) < length:
            break
        try:
            request = json.loads(raw)
            result = dispatch(request['op'], request.get('args', {}), reader=reader)
            reply = {'ok': True, 'data': result}
        except ValueError as exc:
            reply = {'ok': False, 'type': 'ValueError', 'error': str(exc)[:400]}
        except Exception as exc:
            reply = {'ok': False, 'type': type(exc).__name__, 'error': f'{type(exc).__name__}'}
        output = json.dumps(reply, ensure_ascii=False, allow_nan=False).encode()
        if len(output) > MAX_OUTPUT:
            output = json.dumps({'ok': False, 'type': 'ValueError',
                                 'error': 'Owner read output exceeds limit'}).encode()
        stdout.write(struct.pack('>I', len(output)) + output)
        stdout.flush()


def main():
    import resource
    import sys
    resource.setrlimit(resource.RLIMIT_CPU, (15, 15))
    request = json.loads(sys.stdin.buffer.read(MAX_REQUEST + 1))
    # V8 needs virtual address space even with its heap capped at 96 MiB.
    # Only this fixed, unprivileged operation gets the larger address-space cap.
    address_space = (2048 if request.get('op') == 'paseo-health' else 512) * 1024 * 1024
    resource.setrlimit(resource.RLIMIT_AS, (address_space, address_space))
    result = dispatch(request['op'], request.get('args', {}))
    output = json.dumps(result, ensure_ascii=False, allow_nan=False).encode()
    if len(output) > MAX_OUTPUT:
        raise ValueError('Owner read output exceeds limit')
    sys.stdout.buffer.write(output)
