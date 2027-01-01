"""Root-owned service controller. All callers use the same constrained operations.

No command text, filesystem path, environment, or unit contents are accepted
from clients. Registration adopts a currently discovered unit/Compose project.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import pwd
import re
import shutil
import signal
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit
import urllib.error
import urllib.request

from .owner_worker import LOG_TAILS, MAX_LOG_LINES
from . import atomic, paseo
from .controller_helpers import (
    HEALTH_STALE_SECONDS,
    HEALTH_TIMEOUT_SECONDS,
    NoRedirect as _NoRedirect,
    PUSH_DEVICE_ID_RE,
    _probe_opener,
    atomic_json,
    container_runtime as _container_runtime,
    http_health as _http_health,
    memory_limit as _memory_limit,
    probe_url,
    push_device_id,
    rotate_lines,
    sanitize_push_devices,
    service_url as _service_url,
    tail_lines,
    unit_detail,
    validate_log_since,
    validate_service_name,
    validate_service_url,
)

REGISTRY = Path('/var/lib/wrg-services/registry.json')
# Root-written, owner-group-readable hand-off to the guard daemon (which runs
# as the owner and cannot read the 0700 registry directory): alert snooze,
# web config change requests, push subscriptions. Never holds app secrets.
SHARED = Path('/var/lib/wrg-shared')
SNOOZE_CHOICES = (0, 60, 240, 480, 1440)
SOCKET = '/run/wrg-services/control.sock'
ROOT = Path(__file__).resolve().parents[1]
ACTIONS = ('enable', 'disable', 'autostart-on', 'autostart-off', 'start', 'stop', 'restart', 'remove')
FOUNDATION = {
    'docker.service': ('Docker', 'Docker 앱 전체의 실행에 영향을 줍니다.'),
    'ssh.service': ('SSH', 'SSH 접속과 연결된 소켓에 영향을 줍니다.'),
    'tailscaled.service': ('Tailscale', '외부 관리 화면과 Tailscale 연결에 영향을 줍니다.'),
    'wsl-resource-guard.service': ('Resource Guard', '자원 감시와 경보 알림이 중단될 수 있습니다.'),
}
# Optional integration; all other application labels come from discovery/registry.
APP_PORTS = {'opencode-web': 4096}
ACTIVATION_SOCKETS = {'ssh.service': 'ssh.socket', 'docker.service': 'docker.socket'}
# Boot recovery can start from two units at once; the later one waits instead of failing.
RESTORE_LOCK_WAIT_SECONDS = 120
DOCKER_START_TIMEOUT = 90
RESTORE_HEALTH_WAIT_SECONDS = 120
# An owner's '<project>-startup.service' oneshot is that Compose project's own
# verified start procedure. Its WRG drop-in admits a start only while autostart
# is on or after an explicit start in this boot, so timers that Require= the
# unit cannot bypass autostart-off or stop.
LAUNCHER_SUFFIX = '-startup.service'
LAUNCHER_TIMEOUT = 660
LAUNCH_RUNTIME = Path('/run/wrg-services/launch')
LINGER_DIR = Path('/var/lib/systemd/linger')
EXCLUDED = ('wrg-', 'devbox-wsl-service-recovery', 'systemd-', 'user@', 'getty@', 'serial-getty@', 'dbus', 'init', 'shutdown', 'reboot', 'halt', 'poweroff')


class ControlError(Exception):
    def __init__(self, message: str, *, code: str = ''):
        super().__init__(message)
        self.code = code


def command(*args: str, timeout: int = 70, check: bool = True) -> str:
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                            env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LANG': 'C.UTF-8', 'HOME': '/root'})
    if check and result.returncode:
        raise ControlError((result.stderr.strip() or result.stdout.strip() or f'{args[0]} failed')[-3000:])
    return result.stdout.strip()


class Controller:
    def __init__(self, registry: Path = REGISTRY, run=command, shared: Path = SHARED):
        self.registry = registry
        self.run = run
        self.shared = shared
        self._owner_lock = threading.Lock()
        self._owner_cache = None
        self._owner_at = 0.0
        self._monitor_lock = threading.Lock()
        self._monitor_cache: dict = {}
        self._monitor_at = 0.0
        # History/alerts caches use their own lock so reading days of JSONL
        # never queues behind (or stalls) a monitor snapshot.
        self._history_lock = threading.Lock()
        self._history_cache: dict = {}
        self._alerts_cache: dict | None = None
        self._alerts_at = 0.0
        self._disk_history_cache: list = []
        self._disk_history_at = 0.0
        self._disk_lock = threading.Lock()
        self._snapshot_lock = threading.Lock()
        self._snapshot_cache: dict | None = None
        self._snapshot_at = 0.0
        # Protects shared health, summary, docker-df, and leak caches across server/sampler threads.
        self._state_lock = threading.Lock()
        # Per-service HTTP health from the background sampler, keyed by id.
        self._health: dict[str, dict] = {}
        self._paseo_health: dict | None = None
        self._paseo_invocation: str | None = None
        self._summary_rows: list | None = None
        self._summary_rows_at = 0.0
        self._docker_df_cache: dict | None = None
        self._docker_df_at = 0.0
        self._leaks_cache: list[dict] | None = None
        self._leaks_at = 0.0
        self.launch_runtime = LAUNCH_RUNTIME
        self.linger_dir = LINGER_DIR
        self._launcher_checks: dict[str, tuple[float, str]] = {}
        self._worker_lock = threading.Lock()
        self._owner_worker = None
        self._owner_worker_uid: int | None = None
        self._slow_worker = None
        self._slow_worker_uid: int | None = None

    def close(self) -> None:
        with self._worker_lock:
            for attr, uid_attr in (('_owner_worker', '_owner_worker_uid'), ('_slow_worker', '_slow_worker_uid')):
                worker = getattr(self, attr)
                if worker is not None:
                    worker.close()
                    setattr(self, attr, None)
                    setattr(self, uid_attr, None)

    def _wake_guard(self) -> None:
        """Send SIGHUP to the verified running Guard process so config changes apply immediately."""
        try:
            owner = pwd.getpwnam(self.load()['owner'])
            state = self._owner_context().get('state') or {}
            pid = state.get('writer_pid')
            ticks = state.get('writer_start_ticks')
            if type(pid) is not int or pid <= 1 or type(ticks) is not int or ticks <= 0:
                return
            from .processes import signal_verified_sighup
            signal_verified_sighup(pid, ticks, owner.pw_uid)
        except (OSError, KeyError, ControlError, ValueError):
            pass

    def write_shared(self, name: str, value: object) -> None:
        """0640 root:<owner group> file the guard daemon can read."""
        owner = pwd.getpwnam(self.load()['owner'])
        atomic.write_json(self.shared / name, value, mode=0o640,
                          owner=(0, owner.pw_gid) if os.geteuid() == 0 else None)

    def read_shared(self, name: str) -> dict:
        try:
            data = json.loads((self.shared / name).read_text())
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def snooze(self, minutes: object, actor: str = '') -> dict:
        """Pause alert *reminders* for a while; transitions still notify."""
        if isinstance(minutes, bool) or minutes not in SNOOZE_CHOICES:
            raise ControlError('일시 정지 시간을 다시 선택하세요.')
        until = time.time() + minutes * 60 if minutes else 0
        self.write_shared('alert-snooze.json', {'until': until, 'actor': actor[:160],
                                                'created_at': time.time()})
        with self._monitor_lock:
            self._monitor_cache = {}
        if not minutes:
            return {'message': '재알림 일시 정지를 해제했습니다.', 'until': 0}
        label = f'{minutes // 60}시간' if minutes >= 60 else f'{minutes}분'
        return {'message': f'{label} 동안 재알림을 보내지 않습니다. 새 경보와 상태 변화는 계속 알립니다.',
                'until': until}

    def request_config_change(self, key: object, value: object, actor: str = '') -> dict:
        """Queue a numeric setting change for the guard daemon to apply."""
        # Serialize the entire check + write across controller instances. Only
        # a matching terminal result releases the slot, even after expiry or
        # a guard restart. The daemon is the sole writer of that result.
        with self.mutation(wait=5):
            pending = self.config_request_status()
            if pending.get('state') == 'pending':
                raise ControlError(f'{pending["key"]} = {pending["value"]} 적용 대기 중입니다. '
                                   '처리 결과를 확인한 뒤 다시 변경하세요.', code='config_pending')
            return self._request_config_change_locked(key, value, actor)

    def request_config_batch(self, changes: object, disk_thresholds: object = None, actor: str = '') -> dict:
        """Queue a batch of allowed config changes (+ optional per-drive thresholds) for the guard daemon."""
        with self.mutation(wait=5):
            pending = self.config_request_status()
            if pending.get('state') == 'pending':
                raise ControlError(f'{pending.get("key", "설정")} 적용 대기 중입니다. '
                                   '처리 결과를 확인한 뒤 다시 변경하세요.', code='config_pending')
            return self._request_config_batch_locked(changes, disk_thresholds, actor)

    def _request_config_batch_locked(self, changes: object, disk_thresholds: object, actor: str) -> dict:
        from .config import (ZERO_DISABLES_ALERT, _drive_row, coerce_config_value,
                             is_web_editable, validate_batch_relations, validate_web_routing)
        if changes is None:
            changes = {}
        if not isinstance(changes, dict) or len(changes) > 64:
            raise ControlError('변경할 설정 목록 형식이 올바르지 않습니다.')
        if disk_thresholds is not None and (not isinstance(disk_thresholds, dict) or len(disk_thresholds) > 26):
            raise ControlError('드라이브별 임계값 형식이 올바르지 않습니다.')
        if not changes and not disk_thresholds:
            raise ControlError('변경할 설정이 없습니다.')
        typed_changes: dict[str, object] = {}
        for key, value in changes.items():
            if not isinstance(key, str) or not is_web_editable(key):
                raise ControlError(f'{key}: 웹에서 바꿀 수 없는 설정입니다.')
            try:
                typed = coerce_config_value(key, value)
            except ValueError as exc:
                raise ControlError(f'{key}: {exc}') from None
            if key in ZERO_DISABLES_ALERT and typed == 0:
                raise ControlError(f'{key}: 경보를 끄는 값은 PC 터미널의 wrg config set으로만 설정할 수 있습니다.')
            typed_changes[key] = typed
        typed_disks: dict[str, dict[str, float]] | None = None
        if disk_thresholds is not None:
            typed_disks = {}
            for drive, limits in disk_thresholds.items():
                if not isinstance(drive, str) or len(drive) != 1 or not drive.isalpha():
                    raise ControlError('드라이브 문자가 올바르지 않습니다.')
                letter = drive.upper()
                if limits == {}:
                    typed_disks[letter] = {}
                else:
                    row, problem = _drive_row(letter, limits)
                    if problem:
                        raise ControlError(f'disk_thresholds.{letter}: {problem}')
                    typed_disks[letter] = row
        settings = self._owner_settings()
        try:
            for ckey, cval in typed_changes.items():
                if isinstance(cval, str):
                    validate_web_routing(settings, ckey, cval)
            validate_batch_relations(settings, typed_changes, typed_disks)
        except ValueError as exc:
            raise ControlError(str(exc)) from None
        request: dict[str, object] = {
            'id': os.urandom(8).hex(),
            'key': 'batch',
            'changes': typed_changes,
            'actor': actor[:160],
            'requested_at': time.time(),
            'interval_seconds': settings.interval_seconds,
        }
        if typed_disks is not None:
            request['disk_thresholds'] = typed_disks
        self.write_shared('config-request.json', request)
        self._wake_guard()
        total = len(typed_changes) + (len(typed_disks) if typed_disks is not None else 0)
        return {
            'message': f'설정 {total}건 일괄 변경을 요청했습니다. Guard에 즉시 반영 신호를 보냈습니다.',
            'id': request['id'],
            'interval_seconds': settings.interval_seconds,
        }

    def _request_config_change_locked(self, key: object, value: object, actor: str) -> dict:
        from .config import (ZERO_DISABLES_ALERT, check_relations,
                             coerce_config_value, is_web_editable, validate_web_routing)
        if not isinstance(key, str) or not is_web_editable(key):
            raise ControlError('웹에서는 허용된 설정만 바꿀 수 있습니다.')
        try:
            typed = coerce_config_value(key, value)
            settings = self._owner_settings()
            if isinstance(typed, str):
                validate_web_routing(settings, key, typed)
            check_relations(settings, key, typed)
        except ValueError as exc:
            raise ControlError(f'{key}: {exc}') from None
        if key in ZERO_DISABLES_ALERT and typed == 0:
            raise ControlError(f'{key}: 경보를 끄는 값은 PC 터미널의 wrg config set으로만 설정할 수 있습니다.')
        request = {'id': os.urandom(8).hex(), 'key': key, 'value': typed,
                   'actor': actor[:160], 'requested_at': time.time(),
                   'interval_seconds': settings.interval_seconds}
        self.write_shared('config-request.json', request)
        self._wake_guard()
        return {'message': f'{key} = {typed!r} 변경을 요청했습니다. '
                           f'Guard에 즉시 반영 신호를 보냈습니다 (최대 {settings.interval_seconds}초).',
                'id': request['id'], 'interval_seconds': settings.interval_seconds}

    def _read_config_request(self) -> dict:
        from .safe_read import read_text
        try:
            request = json.loads(read_text(self.shared / 'config-request.json', max_bytes=32768))
            if (not isinstance(request, dict) or not isinstance(request.get('id'), str)
                    or not request['id'] or len(request['id']) > 64
                    or type(request.get('requested_at')) not in (int, float)
                    or not math.isfinite(request['requested_at'])):
                raise ValueError('Malformed config request')
            is_batch = isinstance(request.get('changes'), dict) or isinstance(request.get('disk_thresholds'), dict)
            if not is_batch:
                val = request.get('value')
                valid_val = (
                    (type(val) in (int, float) and math.isfinite(val))
                    or isinstance(val, (str, bool))
                )
                if not isinstance(request.get('key'), str) or not valid_val:
                    raise ValueError('Malformed config request')
            return request
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, TypeError, OverflowError):
            raise ControlError('설정 요청 파일을 확인할 수 없습니다. Guard와 서비스 관리자 상태를 확인하세요.',
                               code='config_unavailable') from None

    def config_request_status(self, identifier: object = None) -> dict:
        if identifier is not None and (not isinstance(identifier, str)
                                      or re.fullmatch(r'[0-9a-f]{16}', identifier) is None):
            raise ControlError('설정 요청 ID가 올바르지 않습니다.')
        request = self._read_config_request()
        if not request and identifier is None:
            return {}
        try:
            result = self._owner_read('config-result')
            if not isinstance(result, dict) or (result and (
                    not isinstance(result.get('id'), str) or type(result.get('ok')) is not bool)):
                raise ValueError('Malformed config result')
            context = self._owner_context()
        except (ControlError, ValueError, OSError):
            raise ControlError('설정 처리 결과를 읽지 못했습니다. 적용 여부를 다시 확인하세요.',
                               code='config_unavailable') from None
        target = request.get('id') if identifier is None else identifier
        done = result if result.get('id') == target else None
        if request.get('id') != target:
            if done is None:
                raise ControlError('이 요청의 결과는 더 이상 보관되어 있지 않습니다. 현재 설정값을 확인하세요.',
                                   code='config_not_found')
            request = done  # Keep the previous outcome while the next slot is pending.
        return {'id': target, 'key': request.get('key'), 'value': request.get('value'),
                'requested_at': request.get('requested_at'),
                'interval_seconds': context['settings']['interval_seconds'],
                'daemon_updated_at': context['state'].get('updated_at'),
                'state': 'pending' if done is None else ('applied' if done['ok'] else 'failed'),
                'message': (done or {}).get('message', '')}

    def _push_subscriptions(self) -> list:
        from . import webpush
        subs = webpush.load_json(self.shared / webpush.SUBSCRIPTIONS_FILE, [])
        gone = self._owner_read('gone-endpoints')
        return [s for s in subs if isinstance(s, dict) and s.get('endpoint') not in gone]

    def push_status(self, subscription: object) -> dict:
        """Check this device's exact subscription; never expose other endpoints."""
        from . import webpush
        try:
            sub = webpush.validate_subscription(subscription)
        except ValueError as exc:
            raise ControlError(str(exc)) from None
        with self.mutation(wait=5):
            expired = sub['endpoint'] in self._owner_read('gone-endpoints')
            saved = webpush.load_json(self.shared / webpush.SUBSCRIPTIONS_FILE, [])
            registered = not expired and any(isinstance(row, dict)
                and row.get('endpoint') == sub['endpoint'] and row.get('keys') == sub['keys']
                for row in saved)
            return {'registered': registered, 'expired': expired}

    def push_key(self) -> dict:
        with self.mutation(wait=5):
            return self._push_key_locked()

    def _push_key_locked(self) -> dict:
        """VAPID public key for browser subscription; generated on first use."""
        from . import webpush
        ready, reason = webpush.available()
        if not ready:
            return {'available': False, 'reason': reason, 'subscriptions': 0}
        vapid = self.read_shared(webpush.VAPID_FILE)
        if not vapid.get('public_key'):
            vapid = webpush.generate_vapid()
            vapid['subject'] = self.load().get('origin', '') or 'https://localhost'
            self.write_shared(webpush.VAPID_FILE, vapid)
        return {'available': True, 'public_key': vapid['public_key'],
                'subscriptions': len(self._push_subscriptions())}

    def push_subscribe(self, subscription: object, label: object = '') -> dict:
        with self.mutation(wait=5):
            return self._push_subscribe_locked(subscription, label)

    def _push_subscribe_locked(self, subscription: object, label: object) -> dict:
        from . import webpush
        if not self._push_key_locked()['available']:
            raise ControlError('이 PC에서는 푸시 알림을 사용할 수 없습니다.')
        try:
            sub = webpush.validate_subscription(subscription)
        except ValueError as exc:
            raise ControlError(str(exc)) from None
        sub['label'] = str(label or '')[:80]
        sub['created_at'] = time.time()
        subs = [s for s in self._push_subscriptions() if s.get('endpoint') != sub['endpoint']]
        subs = (subs + [sub])[-webpush.MAX_SUBSCRIPTIONS:]
        self.write_shared(webpush.SUBSCRIPTIONS_FILE, subs)
        return {'message': f'이 기기의 푸시 등록을 완료했습니다. 등록된 기기 {len(subs)}대.'}

    def push_unsubscribe(self, endpoint: object) -> dict:
        from . import webpush
        if not webpush.endpoint_allowed(endpoint):
            raise ControlError('해제할 브라우저 푸시 구독이 올바르지 않습니다.')
        with self.mutation(wait=5):
            return self._push_unsubscribe_locked(endpoint)

    def _push_unsubscribe_locked(self, endpoint: str) -> dict:
        from . import webpush
        subs = [s for s in self._push_subscriptions() if s.get('endpoint') != endpoint]
        self.write_shared(webpush.SUBSCRIPTIONS_FILE, subs)
        return {'message': f'이 기기의 푸시 알림을 해제했습니다. 남은 기기 {len(subs)}대.'}

    def push_test(self) -> dict:
        from . import webpush
        if not self._push_subscriptions():
            raise ControlError('등록된 기기가 없습니다. 먼저 이 기기에서 푸시 알림을 켜세요.')
        sent, attempted, detail = webpush.send_all(
            self.shared, None, None,
            {'title': 'Resource Guard 테스트 알림', 'body': '이 기기로 경보 푸시가 도착합니다.',
             'severity': 'test', 'tag': 'wrg-test', 'url': '/#settings'})
        if not sent:
            raise ControlError(f'푸시를 보내지 못했습니다: {detail}')
        return {'message': f'테스트 푸시를 {sent}/{attempted}대에 보냈습니다.'}

    def push_devices(self) -> dict:
        """List registered push devices with opaque hashed IDs (never raw endpoints/keys)."""
        return {'devices': sanitize_push_devices(self._push_subscriptions())}

    def push_delete_device(self, device_id: object) -> dict:
        from . import webpush
        if not isinstance(device_id, str) or not PUSH_DEVICE_ID_RE.fullmatch(device_id):
            raise ControlError('삭제할 기기 ID가 올바르지 않습니다.')
        with self.mutation(wait=5):
            subs = self._push_subscriptions()
            kept = [s for s in subs if push_device_id(str(s.get('endpoint', ''))) != device_id]
            if len(kept) == len(subs):
                raise ControlError('해당 푸시 기기를 찾을 수 없습니다.')
            self.write_shared(webpush.SUBSCRIPTIONS_FILE, kept)
            return {'message': f'푸시 기기를 삭제했습니다. 남은 기기 {len(kept)}대.', 'subscriptions': len(kept)}

    def push_test_device(self, device_id: object) -> dict:
        from . import webpush
        if not isinstance(device_id, str) or not PUSH_DEVICE_ID_RE.fullmatch(device_id):
            raise ControlError('테스트할 기기 ID가 올바르지 않습니다.')
        vapid = self.read_shared(webpush.VAPID_FILE)
        if not vapid.get('private_key'):
            raise ControlError('푸시 VAPID 키가 아직 준비되지 않았습니다.')
        subs = self._push_subscriptions()
        target = next((s for s in subs if push_device_id(str(s.get('endpoint', ''))) == device_id), None)
        if target is None:
            raise ControlError('해당 푸시 기기를 찾을 수 없습니다.')
        subject = vapid.get('subject') or self.load().get('origin', '') or 'https://localhost'
        try:
            normalized = webpush.validate_subscription(target)
        except ValueError as exc:
            raise ControlError(f'구독 형식이 올바르지 않습니다: {exc}') from None
        ok, detail, gone = webpush.send(
            normalized, vapid, subject,
            {'title': 'Resource Guard 개별 기기 테스트', 'body': '선택한 기기로 경보 푸시가 정상 도착합니다.',
             'severity': 'test', 'tag': 'wrg-test-device', 'url': '/#settings'},
        )
        if gone:
            with self.mutation(wait=5):
                kept = [s for s in self._push_subscriptions() if s.get('endpoint') != target.get('endpoint')]
                self.write_shared(webpush.SUBSCRIPTIONS_FILE, kept)
            raise ControlError(f'구독이 만료돼 목록에서 제거했습니다 ({detail}).')
        if not ok:
            raise ControlError(f'개별 기기 푸시 전송 실패: {detail}')
        label = target.get('label') or device_id
        return {'message': f'{label} 기기로 테스트 푸시를 보냈습니다 ({detail}).'}

    def snooze_until(self) -> float:
        until = self.read_shared('alert-snooze.json').get('until')
        return until if isinstance(until, (int, float)) and until > time.time() else 0

    def _invalidate_snapshot(self) -> None:
        with self._snapshot_lock:
            self._snapshot_cache = None
            self._snapshot_at = 0.0

    def load(self) -> dict:
        try:
            return json.loads(self.registry.read_text())
        except FileNotFoundError:
            raise ControlError('서비스 관리가 설치되지 않았습니다. install-services.sh를 실행하세요.') from None

    @contextmanager
    def _file_lock(self, name: str, wait: float, busy: str):
        self.registry.parent.mkdir(parents=True, exist_ok=True)
        with (self.registry.parent / name).open('a') as handle:
            deadline = time.monotonic() + wait
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise ControlError(busy) from None
                    time.sleep(0.2)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    @contextmanager
    def mutation(self, wait: float = 0.0):
        try:
            with self._file_lock('operation.lock', wait, '다른 작업이 진행 중입니다. 완료 후 다시 시도하세요.'):
                yield
        finally:
            self._invalidate_snapshot()

    def _launcher_lock(self, entry: dict, wait: float):
        # Held around a startup unit invocation, outside the registry lock, so a
        # long start neither blocks other services nor runs twice concurrently.
        return self._file_lock(f"launcher-{entry['id']}.lock", wait, '시작 절차가 이미 진행 중입니다.')

    def _launch_paths(self, identifier: str) -> tuple[Path, Path, Path]:
        """Autostart flag (persistent), start permit and stop marker (this boot)."""
        return (self.shared / 'launch' / identifier, self.launch_runtime / (identifier + '.start'),
                self.launch_runtime / (identifier + '.stop'))

    def launch_dropin(self, identifier: str) -> str:
        # Keep this text byte-stable: an app's own unit tooling may admit the
        # drop-in only when it matches exactly, comments included.
        autostart, start, stop = self._launch_paths(identifier)
        return ('# WSL Resource Guard decides whether this startup may run: autostart on, or an\n'
                '# explicit start in this boot, and not stopped in this boot. Keeps the user\n'
                '# manager and timers that Require= this unit from bypassing autostart-off.\n'
                f'[Unit]\nConditionPathExists=|{autostart}\nConditionPathExists=|{start}\n'
                f'ConditionPathExists=!{stop}\n')

    @staticmethod
    def _touch(path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.parent.chmod(0o755)  # The owner's service manager must be able to stat it.
        path.touch(exist_ok=True)

    def _sync_launch_autostart(self, entry: dict) -> None:
        flag = self._launch_paths(entry['id'])[0]
        if entry['autostart']:
            self._touch(flag)
        else:
            flag.unlink(missing_ok=True)

    def _permit_launch(self, entry: dict, allowed: bool) -> None:
        _, start, stop = self._launch_paths(entry['id'])
        (stop if allowed else start).unlink(missing_ok=True)
        self._touch(start if allowed else stop)

    def _user_systemctl(self, owner: str, *args: str, timeout: int = 70) -> str:
        # The owner's manager performs the operation, so this works from the
        # controller's read-only-home sandbox and never opens owner paths.
        return self.run('systemctl', '--user', f'--machine={owner}@', *args, timeout=timeout)

    def launcher_state(self, owner: str, unit: str) -> dict:
        output = self._user_systemctl(owner, 'show', unit, '--property=LoadState,ActiveState,SubState,'
                                      'Result,Type,RemainAfterExit,ConditionResult')
        return dict(line.split('=', 1) for line in output.splitlines() if '=' in line)

    def _unit_conditions(self, owner: str, unit: str) -> set:
        bus = ('busctl', '--user', f'--machine={owner}@', '--json=short')
        try:
            path = json.loads(self.run(*bus, 'call', 'org.freedesktop.systemd1', '/org/freedesktop/systemd1',
                                       'org.freedesktop.systemd1.Manager', 'LoadUnit', 's', unit))['data'][0]
            if not isinstance(path, str) or not path.startswith('/org/freedesktop/systemd1/unit/'):
                raise ValueError(path)
            rows = json.loads(self.run(*bus, 'get-property', 'org.freedesktop.systemd1', path,
                                       'org.freedesktop.systemd1.Unit', 'Conditions'))['data']
            return {(row[0], row[1], row[2], row[3]) for row in rows}
        except (ValueError, KeyError, IndexError, TypeError):
            raise ControlError(f'{unit}의 실행 조건을 확인하지 못했습니다.') from None

    def launcher_problem(self, owner: str, identifier: str, unit: str, state: dict | None = None) -> str:
        """Why a bound startup unit cannot be trusted to honour WRG autostart ('' when it can)."""
        state = state if state is not None else self.launcher_state(owner, unit)
        if state.get('LoadState') != 'loaded':
            return f'시작 unit {unit}을(를) 불러오지 못했습니다 ({state.get("LoadState") or "unknown"}).'
        if state.get('Type') != 'oneshot' or state.get('RemainAfterExit') != 'yes':
            return f'시작 unit {unit}은(는) RemainAfterExit=yes인 oneshot이어야 합니다.'
        autostart, start, stop = (str(p) for p in self._launch_paths(identifier))
        required = {('ConditionPathExists', True, False, autostart), ('ConditionPathExists', True, False, start),
                    ('ConditionPathExists', False, True, stop)}
        conditions = self._unit_conditions(owner, unit)
        # Any other triggering condition could admit a start on its own.
        if not required <= conditions or any(c[1] and c not in required for c in conditions):
            return f'시작 unit {unit}에 WRG 실행 조건이 없거나 다른 시작 조건이 섞여 있어 자동 실행 끄기를 보장할 수 없습니다.'
        return ''

    def _registry_owner(self) -> str | None:
        try:
            return self.load()['owner']
        except ControlError:
            return None

    def _bind_launcher(self, candidate: dict, owner: str) -> None:
        unit = candidate['target'] + LAUNCHER_SUFFIX
        try:
            state = self.launcher_state(owner, unit)
            if state.get('LoadState') == 'not-found':
                return
            candidate['launcher'] = unit
            problem = self.launcher_problem(owner, candidate['id'], unit, state)
        except (ControlError, subprocess.TimeoutExpired):
            problem = '소유자 사용자 서비스 관리자를 확인하지 못했습니다. linger와 user@ 서비스를 확인하세요.'
        if problem:
            candidate['launcher_error'] = problem

    def _ensure_user_manager(self, owner: str) -> None:
        if not (self.linger_dir / owner).exists():
            raise ControlError(f'{owner} 계정의 linger가 꺼져 있어 사용자 시작 unit을 부팅 복구에 사용할 수 없습니다 '
                               '(loginctl enable-linger).')
        self.run('systemctl', 'start', f'user@{pwd.getpwnam(owner).pw_uid}.service', timeout=90)

    def _start_launcher(self, owner: str, entry: dict, *, wait: bool, rerun: bool = False) -> str:
        unit = entry['launcher']
        self._ensure_user_manager(owner)
        state = self.launcher_state(owner, unit)
        problem = self.launcher_problem(owner, entry['id'], unit, state)
        if problem:
            raise ControlError(problem)
        group = self.containers(entry['target'])
        if state.get('ActiveState') in ('activating', 'reloading'):
            if not wait:
                return '시작 절차가 이미 진행 중입니다.'
            verb = 'start'  # Join the running start job instead of cancelling it.
        elif not rerun and state.get('ActiveState') == 'active' and group and all(
                c['state']['Status'] == 'running' for c in group):
            return '이미 실행 중입니다. 시작 절차를 다시 실행하지 않았습니다.'
        else:
            verb = 'restart'  # A RemainAfterExit oneshot would ignore a plain start.
        if not wait:
            self._user_systemctl(owner, verb, '--no-block', unit)
            return f'{unit} 시작 절차를 요청했습니다. 완료까지 수 분 걸릴 수 있으니 상태를 다시 확인하세요.'
        self._user_systemctl(owner, verb, unit, timeout=LAUNCHER_TIMEOUT)
        after = self.launcher_state(owner, unit)
        if after.get('ActiveState') != 'active':
            reason = ('실행 조건 미충족' if after.get('ConditionResult') == 'no'
                      else after.get('Result') or after.get('ActiveState') or 'unknown')
            raise ControlError(f'{unit} 시작 절차 실패: {reason}')
        return f'{unit} 시작 절차 완료'

    def unit_state(self, target: str) -> dict:
        fields = ('Id,LoadState,ActiveState,SubState,Type,RemainAfterExit,UnitFileState,MemoryCurrent,'
                  'MemoryHigh,MemoryMax,Result,TriggeredBy,FragmentPath,NRestarts,InvocationID')
        output = self.run('systemctl', 'show', target, '--property=' + fields)
        return dict(line.split('=', 1) for line in output.splitlines() if '=' in line)

    def unit_states(self, targets: list[str]) -> dict[str, dict]:
        """Batch `systemctl show` into a single subprocess for live snapshots (3x faster)."""
        if len(targets) <= 1 or self.run is not command:
            return {}
        fields = ('Id,LoadState,ActiveState,SubState,Type,RemainAfterExit,UnitFileState,MemoryCurrent,'
                  'MemoryHigh,MemoryMax,Result,TriggeredBy,FragmentPath,NRestarts,InvocationID')
        try:
            output = self.run('systemctl', 'show', *targets, '--property=' + fields)
        except (ControlError, subprocess.TimeoutExpired):
            return {}
        blocks = [b for b in output.split('\n\n') if b.strip()]
        if len(blocks) != len(targets):
            return {}
        parsed: dict[str, dict] = {}
        for target, block in zip(targets, blocks):
            parsed[target] = dict(line.split('=', 1) for line in block.splitlines() if '=' in line)
        return parsed

    def containers(self, target: str | None = None) -> list[dict]:
        if self.unit_state('docker.service').get('ActiveState') != 'active':
            raise ControlError('Docker가 중지되어 있습니다.')
        label = 'com.docker.compose.project' + (f'={target}' if target else '')
        ids = self.run('docker', 'ps', '-aq', '--filter', 'label=' + label).split()
        if not ids:
            return []
        fmt = '\t'.join('{{json ' + field + '}}' for field in
                        ('.Id', '.Name', '.State', '.HostConfig.RestartPolicy', '.Config.Labels', '.RestartCount'))
        output = self.run('docker', 'inspect', '--format', fmt, *ids)
        result = []
        for line in output.splitlines():
            parts = line.split('\t')
            identifier, name, state, policy, labels = map(json.loads, parts[:5])
            restart_count = int(json.loads(parts[5])) if len(parts) >= 6 else 0
            if not re.fullmatch('[a-f0-9]{64}', identifier):
                raise ControlError('잘못된 Docker 컨테이너 ID입니다.')
            if str(labels.get('com.docker.compose.oneoff', '')).lower() == 'true':
                continue
            result.append({'id': identifier, 'name': name.lstrip('/'), 'state': state,
                           'policy': policy.get('Name', 'no'), 'labels': labels,
                           'restart_count': restart_count})
        return result

    def discover(self) -> list[dict]:
        candidates = []
        output = self.run('systemctl', 'list-unit-files', '--type=service', '--no-legend', '--no-pager')
        for line in output.splitlines():
            parts = line.split()
            if len(parts) < 2:
                continue
            target, state = parts[:2]
            if (not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.@:-]*\.service', target)
                    or target.startswith(EXCLUDED) or '@.' in target or state in ('alias', 'masked', 'masked-runtime')):
                continue
            name, notice = FOUNDATION.get(target, (target.removesuffix('.service'), ''))
            if target == paseo.UNIT:
                name, notice = 'Paseo', paseo.NOTICE
            candidates.append({'key': 'systemd:' + target, 'id': target.removesuffix('.service'),
                               'kind': 'systemd', 'target': target,
                               'name': 'OpenCode Web' if target == 'opencode-web.service' else name,
                               'category': 'foundation' if target in FOUNDATION else 'app', 'notice': notice,
                               'owned': target == 'opencode-web.service', 'autostart': state.startswith('enabled')})
        if not any(c['target'] == 'opencode-web.service' for c in candidates):
            # A fixed, root-owned template is the only service content installable by the API.
            candidates.append({'key': 'systemd:opencode-web.service', 'id': 'opencode-web',
                               'kind': 'systemd', 'target': 'opencode-web.service', 'name': 'OpenCode Web',
                               'category': 'app', 'notice': '', 'owned': True, 'autostart': False})
        try:
            containers = self.containers()
        except ControlError:
            containers = []  # systemd discovery still works when Docker is stopped.
        projects: dict[str, list] = {}
        for container in containers:
            project = container['labels'].get('com.docker.compose.project', '')
            if re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,99}', project):
                projects.setdefault(project, []).append(container)
        owner = self._registry_owner() if projects else None
        for project, group in sorted(projects.items()):
            candidate = {'key': 'compose:' + project, 'id': 'compose-' + project,
                         'kind': 'compose', 'target': project, 'name': project,
                         'category': 'app', 'notice': '', 'owned': False,
                         'autostart': any(c['policy'] != 'no' for c in group),
                         'directory': group[0]['labels'].get('com.docker.compose.project.working_dir', '')}
            if owner:
                self._bind_launcher(candidate, owner)
            candidates.append(candidate)
        return candidates

    def init(self, owner: str, origin: str) -> None:
        with self.mutation():
            if self.registry.exists():
                return
            wanted = {'systemd:opencode-web.service', *(f'systemd:{u}' for u in FOUNDATION)}
            candidates = [c for c in self.discover() if c['key'] in wanted
                          and (not c['owned'] or self.unit_state(c['target']).get('LoadState') == 'loaded')]
            for candidate in candidates:
                port = APP_PORTS.get(candidate['target'].removesuffix('.service'))
                candidate['url'] = _service_url(origin, port)
            atomic_json(self.registry, {'version': 1, 'owner': owner, 'origin': origin, 'services': candidates})

    def snapshot(self) -> dict:
        # Each row costs a `systemctl show`; reuse a fresh-enough answer (O2).
        with self._snapshot_lock:
            if (self._snapshot_cache is not None
                    and time.monotonic() - self._snapshot_at < 5):
                return self._snapshot_cache
            result = self._collect_snapshot()
            self._snapshot_cache = result
            self._snapshot_at = time.monotonic()
            return result

    def _collect_snapshot(self) -> dict:
        data = self.load()
        docker_error = ''
        try:
            containers = self.containers() if any(s['kind'] == 'compose' for s in data['services']) else []
        except (ControlError, subprocess.TimeoutExpired):
            containers = []
            docker_error = 'Docker 상태를 조회하지 못했습니다. 서비스 제어 로그를 확인하세요.'
        systemd_targets = [e['target'] for e in data['services'] if e['kind'] == 'systemd']
        batched_units = self.unit_states(systemd_targets)
        rows = []
        for entry in data['services']:
            row = dict(entry)
            row.update(memory_bytes=None, error='', drift=False)
            runtime = None
            try:
                if entry['kind'] == 'systemd':
                    state = batched_units.get(entry['target']) or self.unit_state(entry['target'])
                    runtime = state.get('InvocationID')
                    row['state'] = state.get('ActiveState', 'unknown')
                    row['systemd_substate'] = state.get('SubState', '')
                    row['detail'] = unit_detail(state)
                    row['autostart'] = state.get('UnitFileState', '').startswith('enabled')
                    row['autostart_label'] = state.get('UnitFileState') or 'not-found'
                    row['registered'] = state.get('LoadState') != 'not-found'
                    memory = state.get('MemoryCurrent', '')
                    row['memory_bytes'] = int(memory) if memory.isdigit() and int(memory) < 2**63 else None
                    row['memory_high'] = _memory_limit(state.get('MemoryHigh', ''))
                    row['memory_max'] = _memory_limit(state.get('MemoryMax', ''))
                    row['triggers'] = state.get('TriggeredBy', '').split()
                    if entry['target'] == paseo.UNIT:
                        restarts = state.get('NRestarts', '')
                        row['restart_count'] = int(restarts) if restarts.isdigit() else None
                        row['notice'] = paseo.NOTICE
                    if state.get('Result', 'success') != 'success':
                        row['error'] = state['Result']
                else:
                    group = [c for c in containers if c['labels'].get('com.docker.compose.project') == entry['target']]
                    runtime = _container_runtime(group)
                    running = sum(c['state']['Status'] == 'running' for c in group)
                    # Docker keeps the last health result on exited containers;
                    # only a running container can be unhealthy now.
                    unhealthy = any(c['state']['Status'] == 'running'
                                    and c['state'].get('Health', {}).get('Status') == 'unhealthy'
                                    for c in group)
                    row['state'] = ('unknown' if docker_error else 'missing' if not group else
                                    'degraded' if unhealthy or 0 < running < len(group) else
                                    'active' if running == len(group) else 'inactive')
                    row['detail'] = f'{running}/{len(group)} 컨테이너 실행'
                    row['registered'] = True
                    memory = 0
                    found = False
                    container_rows = []
                    for c in group:
                        c_mem: int | None = None
                        for path in (Path('/sys/fs/cgroup/system.slice') / f"docker-{c['id']}.scope/memory.current",
                                     Path('/sys/fs/cgroup/docker') / c['id'] / 'memory.current'):
                            try:
                                c_mem = int(path.read_text())
                                memory += c_mem
                                found = True
                                break
                            except (OSError, ValueError):
                                pass
                        health_obj = c['state'].get('Health') if isinstance(c['state'].get('Health'), dict) else {}
                        health_status = str(health_obj.get('Status', ''))
                        health_log: list[str] = []
                        if health_status in ('unhealthy', 'starting') and isinstance(health_obj.get('Log'), list):
                            for entry_log in health_obj['Log'][-3:]:
                                if not isinstance(entry_log, dict):
                                    continue
                                code = entry_log.get('ExitCode')
                                out_txt = ' '.join(str(entry_log.get('Output') or '').split())
                                clean = ''.join(ch for ch in out_txt if ch.isprintable())[:160]
                                if clean or code is not None:
                                    health_log.append(f"exit {code}: {clean}" if clean else f"exit {code}")
                        c_row: dict[str, object] = {
                            'name': c['name'],
                            'state': c['state']['Status'],
                            'health': health_status,
                            'restart_policy': c['policy'],
                            'restart_count': int(c.get('restart_count') or 0),
                        }
                        if c_mem is not None:
                            c_row['memory_bytes'] = c_mem
                        if health_log:
                            c_row['health_log'] = health_log
                        container_rows.append(c_row)
                    row['containers'] = container_rows
                    row['drift'] = any((c['policy'] != 'no') != bool(entry['autostart']) for c in group)
                    row['error'] = docker_error or ('Docker 재시작 정책이 설정과 다릅니다. 자동 실행 설정을 다시 적용하세요.' if row['drift'] else '')
                    row['memory_bytes'] = memory if found else None
                    row['autostart_label'] = 'enabled' if entry['autostart'] else 'disabled'
                    if entry.get('launcher'):
                        self._launcher_row(row, data['owner'], entry)
            except (ControlError, subprocess.TimeoutExpired):
                row.update(state='unknown', error='서비스 상태를 조회하지 못했습니다. 서비스 제어 로그를 확인하세요.',
                           detail='상태 조회 실패')
            with self._state_lock:
                health = self._health.get(entry['id'])
                paseo_health = self._paseo_health
                paseo_invocation = self._paseo_invocation
            if health and health.get('url') == entry.get('url'):
                row['health'] = _http_health(health, runtime)
            if runtime:
                # Distinguish restarts even when memory never fell between samples.
                row['generation'] = hashlib.sha256(json.dumps(runtime).encode()).hexdigest()[:24]
            if entry['kind'] == 'systemd' and entry['target'] == paseo.UNIT:
                row.pop('health', None)
                if row['state'] == 'active':
                    same_run = paseo_invocation and paseo_invocation == state.get('InvocationID')
                    row['health'] = (paseo.fresh_health(paseo_health)
                                     if paseo_health and same_run else paseo.pending_health())
            rows.append(row)
        return {'services': rows, 'origin': data['origin'], 'updated_at': time.time()}

    def _launcher_row(self, row: dict, owner: str, entry: dict) -> None:
        unit = entry['launcher']
        try:
            state = self.launcher_state(owner, unit)
            checked = self._launcher_checks.get(entry['id'])
            if checked is None or time.monotonic() - checked[0] >= 60:
                checked = (time.monotonic(), self.launcher_problem(owner, entry['id'], unit, state))
                self._launcher_checks[entry['id']] = checked
        except (ControlError, subprocess.TimeoutExpired):
            row['launcher_state'] = 'unknown'
            row['error'] = row['error'] or '시작 절차 상태를 확인하지 못했습니다.'
            return
        row['launcher_state'] = state.get('ActiveState', 'unknown')
        row['detail'] += f" · 시작 절차 {row['launcher_state']}"
        if checked[1]:
            row['error'] = checked[1]
        elif self._launch_paths(entry['id'])[0].exists() != bool(entry['autostart']):
            row['drift'] = True
            row['error'] = row['error'] or '시작 절차의 자동 실행 플래그가 설정과 다릅니다. 자동 실행 설정을 다시 적용하세요.'

    def register(self, key: str, name: str | None = None, url: str | None = None) -> dict:
        if name is not None:
            try:
                name = validate_service_name(name)
            except ValueError as exc:
                raise ControlError(str(exc)) from None
        if url is not None:
            try:
                url = validate_service_url(url)
            except ValueError as exc:
                raise ControlError(str(exc)) from None
        with self.mutation():
            data = self.load()
            if any(s['key'] == key for s in data['services']):
                raise ControlError('이미 등록된 서비스입니다.')
            entry = next((c for c in self.discover() if c['key'] == key), None)
            if entry is None:
                raise ControlError('현재 발견된 서비스만 등록할 수 있습니다. 목록을 새로고침하세요.')
            if any(s['id'] == entry['id'] for s in data['services']):
                raise ControlError('같은 ID의 다른 서비스가 이미 등록되어 있습니다.')
            if entry.get('launcher_error'):
                hint = ''
                if entry.get('launcher') and '실행 조건' in entry['launcher_error']:
                    hint = (f"\n~/.config/systemd/user/{entry['launcher']}.d/wrg-launch.conf에 아래 내용을 넣고 "
                            'systemctl --user daemon-reload 후 다시 등록하세요.\n' + self.launch_dropin(entry['id']))
                raise ControlError(entry['launcher_error'] + hint)
            if entry['owned']:
                target = Path('/etc/systemd/system/opencode-web.service')
                if target.is_symlink():
                    raise ControlError('OpenCode unit의 심볼릭 링크를 먼저 확인하세요.')
                if not target.exists():
                    shutil.copyfile(ROOT / 'packaging/opencode-web.service', target)
                    target.chmod(0o644)
                    self.run('systemctl', 'daemon-reload')
            port = APP_PORTS.get(entry['target'].removesuffix('.service'))
            entry['url'] = _service_url(data['origin'], port)
            if name is not None:
                entry['name'] = name.strip()
            if url is not None:
                entry['url'] = url
            data['services'].append(entry)
            atomic_json(self.registry, data)
            if entry.get('launcher'):
                self._sync_launch_autostart(entry)
                return {'message': f"현재 실행·자동 실행 상태를 유지해 등록했습니다. 시작은 {entry['launcher']} 절차를 사용합니다."}
            return {'message': '현재 실행·자동 실행 상태를 유지해 등록했습니다.'}

    def update_service(self, identifier: str, name: object = None, url: object = None) -> dict:
        """Update display name and/or access URL for an already-registered service."""
        if name is None and url is None:
            raise ControlError('변경할 이름 또는 접속 URL을 입력하세요.')
        clean_name: str | None = None
        clean_url: str | None = None
        if name is not None:
            try:
                clean_name = validate_service_name(name)
            except ValueError as exc:
                raise ControlError(str(exc)) from None
        if url is not None:
            try:
                clean_url = validate_service_url(url)
            except ValueError as exc:
                raise ControlError(str(exc)) from None
        with self.mutation():
            data = self.load()
            entry = next((s for s in data['services'] if s['id'] == identifier), None)
            if entry is None:
                raise ControlError('등록된 서비스를 찾을 수 없습니다.')
            if clean_name is not None:
                entry['name'] = clean_name
            if clean_url is not None:
                if entry.get('url') != clean_url:
                    with self._state_lock:
                        self._health.pop(identifier, None)
                entry['url'] = clean_url
            atomic_json(self.registry, data)
            return {'message': f"{entry['name']} 서비스 정보를 수정했습니다.",
                    'id': entry['id'], 'name': entry['name'], 'url': entry.get('url', '')}

    def _set_autostart(self, data: dict, entry: dict, enabled: bool, containers: list[dict]) -> None:
        if entry['kind'] == 'systemd':
            self.run('systemctl', 'enable' if enabled else 'disable', entry['target'])
            # An independently enabled socket must not reactivate a disabled service.
            activation_socket = ACTIVATION_SOCKETS.get(entry['target'])
            if activation_socket and self.unit_state(activation_socket).get('LoadState') == 'loaded':
                self.run('systemctl', 'enable' if enabled else 'disable', activation_socket)
        else:
            # Persist desired state before applying it, so a failed/partial update remains
            # visible as drift and recovery cannot restart a newly disabled project.
            entry['autostart'] = enabled
            atomic_json(self.registry, data)
            if entry.get('launcher'):
                self._sync_launch_autostart(entry)
            if containers:
                self.run('docker', 'update', '--restart=' + ('unless-stopped' if enabled else 'no'),
                         *(c['id'] for c in containers))
        entry['autostart'] = enabled
        atomic_json(self.registry, data)

    def act(self, identifier: str, action: str, confirmed: bool = False, source: str = 'cli') -> dict:
        if action not in ACTIONS:
            raise ControlError('지원하지 않는 동작입니다.')
        with self.mutation():
            data = self.load()
            entry = next((s for s in data['services'] if s['id'] == identifier), None)
            if entry is None:
                raise ControlError('등록된 서비스를 찾을 수 없습니다.')
            if entry['category'] == 'foundation' and not confirmed:
                raise ControlError(entry['notice'] + ' 확인 후 다시 실행하세요 (--confirm).')
            if source == 'web' and entry['target'] == 'tailscaled.service' and action in (
                    'disable', 'stop', 'restart', 'remove', 'autostart-off'):
                raise ControlError('Tailscale 연결·자동 실행을 끄는 작업은 PC의 wrg services 터미널에서 실행하세요.')
            if action == 'remove' and not confirmed:
                raise ControlError('자동 실행 해제·중지 후 등록을 삭제합니다. 확인이 필요합니다 (--confirm).')
            owned_path = Path('/etc/systemd/system/opencode-web.service')
            if action == 'remove' and entry['owned'] and owned_path.is_symlink():
                raise ControlError('심볼릭 링크 서비스는 직접 확인하세요.')
            try:
                containers = self.containers(entry['target']) if entry['kind'] == 'compose' else []
            except (ControlError, subprocess.TimeoutExpired):
                # A pure autostart toggle only records intent in the registry, so it
                # must not fail just because Docker is stopped; drift reporting will
                # surface the unapplied restart policy until the next snapshot.
                if entry['kind'] != 'compose' or action not in ('autostart-on', 'autostart-off'):
                    raise
                containers = []
            if (entry['kind'] == 'compose' and not entry.get('launcher') and not containers
                    and action in ('start', 'restart', 'enable')):
                raise ControlError('기존 컨테이너가 없습니다. 프로젝트에서 Docker Compose로 먼저 생성하세요.')
            if action in ('enable', 'autostart-on', 'disable', 'autostart-off', 'remove'):
                self._set_autostart(data, entry, action in ('enable', 'autostart-on'), containers)
            operation = {'enable': 'start', 'disable': 'stop', 'remove': 'stop'}.get(action, action)
            message = '설정을 적용했습니다.'
            if operation in ('start', 'stop', 'restart'):
                with self._state_lock:
                    self._health.pop(identifier, None)
                if entry['kind'] == 'systemd':
                    activation_socket = ACTIVATION_SOCKETS.get(entry['target'])
                    if activation_socket and operation == 'stop':
                        if self.unit_state(activation_socket).get('LoadState') == 'loaded':
                            self.run('systemctl', 'stop', activation_socket)
                    self.run('systemctl', operation, entry['target'])
                elif entry.get('launcher'):
                    message = self._act_launcher(data['owner'], entry, operation, containers)
                elif containers:
                    # Starting existing containers avoids rebuilding code, rereading .env,
                    # losing deployment overrides, or recreating database volumes.
                    self.run('docker', operation, *(c['id'] for c in containers))
            if action == 'remove':
                if entry['owned'] and owned_path.exists():
                    backup = self.registry.parent / f'opencode-web.service.backup-{time.time_ns()}'
                    shutil.copy2(owned_path, backup)
                    owned_path.unlink()
                    self.run('systemctl', 'daemon-reload')
                data['services'] = [s for s in data['services'] if s['id'] != identifier]
                atomic_json(self.registry, data)
                message = '등록을 삭제했습니다. 프로그램·DB·볼륨·로그는 보존됩니다.'
                if entry.get('launcher'):
                    message += (f" {entry['launcher']}의 WRG 실행 조건 drop-in을 지우기 전에는 "
                                '해당 unit이 시작되지 않습니다.')
            return {'message': message}

    def _act_launcher(self, owner: str, entry: dict, operation: str, containers: list[dict]) -> str:
        unit = entry['launcher']
        if operation == 'stop':
            # The stop marker keeps a Requires= pull-in (e.g. a health timer)
            # from starting the project again during this boot.
            self._permit_launch(entry, False)
            if self.launcher_state(owner, unit).get('ActiveState') in ('activating', 'reloading'):
                self._user_systemctl(owner, 'stop', unit)
                containers = self.containers(entry['target'])
            if containers:
                self.run('docker', 'stop', *(c['id'] for c in containers))
            return '설정을 적용했습니다.'
        with self._launcher_lock(entry, wait=0):
            if self.launcher_state(owner, unit).get('ActiveState') in ('activating', 'reloading'):
                return '시작 절차가 이미 진행 중입니다.'
            self._permit_launch(entry, True)
            running = [c['id'] for c in containers if c['state']['Status'] == 'running']
            if operation == 'restart' and running:
                self.run('docker', 'stop', *running)
            return self._start_launcher(owner, entry, wait=False, rerun=operation == 'restart')

    def logs(self, identifier: str, lines: int = 80, container: object = None, since: object = None) -> dict:
        # Keep direct callers and socket requests on the same bounded contract.
        try:
            lines = int(lines) if type(lines) in (int, str) else 80
        except ValueError:
            lines = 80
        lines = min(max(lines, 1), MAX_LOG_LINES)
        try:
            since_str = validate_log_since(since)
        except ValueError as exc:
            raise ControlError(str(exc)) from None
        container_name = container.strip() if isinstance(container, str) and container.strip() else None
        entry = next((s for s in self.load()['services'] if s['id'] == identifier), None)
        if entry is None:
            raise ControlError('등록된 서비스를 찾을 수 없습니다.')
        container_names: list[str] = []
        if entry['kind'] == 'systemd':
            args = ['journalctl', '-u', entry['target'], '-n', str(lines), '--no-pager', '-o', 'short-iso']
            if since_str:
                args.append('--since=' + since_str)
            output = self.run(*args)
            if not since_str and entry['target'] in LOG_TAILS:
                try:
                    auxiliary = self._owner_read('logs', {'target': entry['target'], 'lines': lines})
                    if not isinstance(auxiliary, str):
                        raise ValueError('Invalid auxiliary log response')
                except (OSError, ValueError, ControlError, subprocess.TimeoutExpired) as exc:
                    auxiliary = f'[보조 로그 읽기 실패: {type(exc).__name__}]'
                output += '\n\n' + auxiliary
        else:
            all_containers = self.containers(entry['target'])[:12]
            container_names = [c['name'] for c in all_containers]
            if container_name is not None:
                selected = [c for c in all_containers if c['name'] == container_name]
                if not selected:
                    raise ControlError('선택한 컨테이너를 찾을 수 없습니다.')
            else:
                selected = all_containers
            chunks = []
            for item in selected:
                cmd = ['docker', 'logs', '--tail', str(lines)]
                if since_str:
                    cmd.extend(['--since', since_str])
                cmd.append(item['id'])
                # Docker logs writes application stderr to stderr; capture both streams.
                if self.run is command:
                    result = subprocess.run(cmd,
                                            capture_output=True, text=True, encoding='utf-8',
                                            errors='replace', timeout=15,
                                            env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin',
                                                 'LANG': 'C.UTF-8', 'HOME': '/root'})
                    text = result.stdout + result.stderr
                else:
                    text = self.run(*cmd)
                if len(selected) > 1 or not since_str:
                    chunks.append(f"[{item['name']}]\n{text[-12000:]}" if len(selected) > 1 else text[-24000:])
                elif text:
                    chunks.append(text[-24000:])
            output = '\n'.join(chunks)
        return {
            'text': output.encode('utf-8')[-100000:].decode('utf-8', errors='ignore'),
            'containers': container_names,
            'fetched_at': time.time(),
        }

    def restore(self, dry_run: bool = False, wait: bool = False) -> dict:
        """Boot recovery applies each registered Compose project's autostart setting.

        Only existing containers are started or stopped; nothing is built, pulled
        or recreated. A project bound to an owner startup unit starts only through
        that unit. ``wait`` (the boot unit) blocks for startup units and health;
        socket callers return after queueing. Every project is attempted and all
        failures are reported together.
        """
        entries = [s for s in self.load()['services'] if s['kind'] == 'compose']
        if not entries:
            return {'message': '복구할 Compose 프로젝트가 없습니다.', 'actions': []}
        report: list[str] = []
        failures: list[str] = []
        docker = self.unit_state('docker.service')
        if docker.get('ActiveState') != 'active':
            wanted = [e['name'] for e in entries if e['autostart']]
            if not wanted:
                return {'message': 'Docker가 중지되어 있고 자동 실행 프로젝트가 없어 변경하지 않았습니다.', 'actions': []}
            if not docker.get('UnitFileState', '').startswith('enabled'):
                return {'message': 'Docker 자동 실행이 꺼져 있어 Compose 복구를 건너뛰었습니다. '
                                   '시작하지 않은 자동 실행 프로젝트: ' + ', '.join(wanted), 'actions': []}
            if dry_run:
                return {'message': '변경 없이 계획만 표시합니다.\nDocker를 시작한 뒤 프로젝트별 설정을 적용합니다.',
                        'actions': ['Docker 시작']}
            # Docker's autostart is on, so it is meant to run; this joins a slow
            # start job or retries one that failed earlier in this boot.
            try:
                self.run('systemctl', 'start', 'docker.service', timeout=DOCKER_START_TIMEOUT)
            except (ControlError, subprocess.TimeoutExpired) as exc:
                raise ControlError('Docker를 시작하지 못해 자동 실행 프로젝트를 복구하지 못했습니다 '
                                   f"({', '.join(wanted)}): {exc}") from None
            report.append('Docker: 시작함')
        planned: list[str] = []
        launchers: list[dict] = []
        failed: set[str] = set()
        with self.mutation(wait=RESTORE_LOCK_WAIT_SECONDS):
            data = self.load()
            entries = [s for s in data['services'] if s['kind'] == 'compose']
            for entry in entries:
                name, launcher = entry['name'], entry.get('launcher')
                try:
                    group = self.containers(entry['target'])
                    policy = 'unless-stopped' if entry['autostart'] else 'no'
                    stopped = [c['id'] for c in group if c['state']['Status'] != 'running']
                    running = [c['id'] for c in group if c['state']['Status'] == 'running']
                    if launcher and not dry_run:
                        self._sync_launch_autostart(entry)
                        _, start, stop = self._launch_paths(entry['id'])
                        # Re-applying autostart supersedes this boot's manual choice.
                        (stop if entry['autostart'] else start).unlink(missing_ok=True)
                    if not group and not (launcher and entry['autostart']):
                        if entry['autostart']:
                            failures.append(f'{name}: 기존 컨테이너가 없습니다. 프로젝트의 배포 절차로 먼저 생성하세요.')
                            failed.add(entry['id'])
                        continue
                    if dry_run:
                        steps = [f"restart={policy} ({len(group)}개 컨테이너)"] if group else []
                        if entry['autostart'] and launcher:
                            steps.append(f'{launcher} 시작 절차 확인')
                        elif entry['autostart'] and stopped:
                            steps.append(f"start {len(stopped)}개")
                        if not entry['autostart'] and running:
                            steps.append(f"stop {len(running)}개")
                        planned.append(f"{name}: {', '.join(steps)}")
                        continue
                    if group:
                        self.run('docker', 'update', '--restart=' + policy, *(c['id'] for c in group))
                    if entry['autostart'] and launcher:
                        launchers.append(entry)
                    elif entry['autostart'] and stopped:
                        self.run('docker', 'start', *stopped)
                        report.append(f'{name}: 기존 컨테이너 {len(stopped)}개 시작')
                    elif entry['autostart']:
                        report.append(f'{name}: 실행 중 유지')
                    elif running:
                        self.run('docker', 'stop', *running)
                        report.append(f'{name}: 자동 실행 꺼짐, 컨테이너 {len(running)}개 중지')
                    else:
                        report.append(f'{name}: 자동 실행 꺼짐, 중지 상태 유지')
                except (ControlError, subprocess.TimeoutExpired, OSError) as exc:
                    failures.append(f'{name}: {exc}')
                    failed.add(entry['id'])
            if dry_run and not failures:
                detail = '\n'.join(planned) if planned else '적용할 변경이 없습니다.'
                return {'message': f'변경 없이 계획만 표시합니다.\n{detail}', 'actions': planned}
        for entry in launchers:
            # Outside the registry lock: a startup procedure may take minutes.
            try:
                with self._launcher_lock(entry, wait=LAUNCHER_TIMEOUT if wait else 0):
                    report.append(f"{entry['name']}: " + self._start_launcher(data['owner'], entry, wait=wait))
            except (ControlError, subprocess.TimeoutExpired, OSError) as exc:
                failures.append(f"{entry['name']}: {exc}")
                failed.add(entry['id'])
        if wait and not dry_run:
            pending = [e for e in entries if e['autostart'] and e['id'] not in failed]
            failures.extend(self._wait_ready(pending))
        if failures:
            raise ControlError('\n'.join(['일부 프로젝트를 복구하지 못했습니다.', *report, '실패:', *failures]))
        return {'message': '\n'.join(['등록된 프로젝트의 자동 실행 설정을 적용했습니다.', *report]), 'actions': report}

    def _wait_ready(self, entries: list[dict]) -> list[str]:
        """Bounded wait until every container runs and passes its own healthcheck."""
        deadline = time.monotonic() + RESTORE_HEALTH_WAIT_SECONDS
        pending = {e['id']: e for e in entries}
        details: dict[str, str] = {}
        while pending:
            for identifier, entry in list(pending.items()):
                try:
                    group = self.containers(entry['target'])
                except (ControlError, subprocess.TimeoutExpired) as exc:
                    details[identifier] = str(exc)
                    continue
                running = sum(c['state']['Status'] == 'running' for c in group)
                unready = [c['name'] for c in group if c['state']['Status'] != 'running'
                           or c['state'].get('Health', {}).get('Status', 'healthy') != 'healthy']
                if group and not unready:
                    del pending[identifier]
                    continue
                details[identifier] = f"{running}/{len(group)} 실행, 미준비: {', '.join(unready) or '컨테이너 없음'}"
            if not pending or time.monotonic() >= deadline:
                break
            time.sleep(2)
        return [f"{e['name']}: {RESTORE_HEALTH_WAIT_SECONDS}초 안에 정상 상태가 되지 않았습니다 ({details.get(i, '')})"
                for i, e in pending.items()]

    def kill_tree(self, pid: int, *, expected_start_ticks: int | None = None, stale_only: bool = False) -> dict:
        """SIGTERM an LLM session or MCP tree root, re-validated at execution time."""
        if pid <= 1:
            raise ControlError('유효하지 않은 PID입니다.')
        from .processes import build_snapshot, descendants_of, is_stale_session, kill_block_reason, signal_verified_process
        owner = pwd.getpwnam(self.load()['owner'])
        settings = self._owner_settings()
        snapshot = build_snapshot(settings.project_roots, uid=owner.pw_uid)
        session = next((item for item in snapshot.sessions if item.root_pid == pid), None)
        group = next((item for item in snapshot.mcp_groups if item.root_pid == pid), None)
        if session is None and group is None:
            raise ControlError(f'PID {pid}는 현재 감지된 LLM 세션·MCP 루트가 아닙니다.')
        root = snapshot.processes.get(pid)
        if expected_start_ticks is not None and (root is None or root.start_ticks != expected_start_ticks):
            raise ControlError('대상 프로세스가 바뀌어 종료하지 않았습니다.')
        if stale_only and (session is None or not is_stale_session(session, settings.stale_session_hours)):
            raise ControlError('현재 오래된 세션이 아니어서 종료하지 않았습니다.')
        reason = kill_block_reason(snapshot.processes.get(pid))
        if reason:
            raise ControlError(reason)
        processes = descendants_of(pid, snapshot.processes)
        for process in processes:
            reason = kill_block_reason(process)
            if reason:
                raise ControlError(reason)
        if not processes:
            raise ControlError('대상 프로세스를 찾지 못했습니다.')
        signalled = 0
        for process in processes:
            if process.uid != owner.pw_uid:
                continue  # The snapshot is uid-filtered already; belt and suspenders.
            try:
                signalled += int(signal_verified_process(process, owner.pw_uid, signal.SIGTERM))
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                raise ControlError(f'PID {process.pid} 종료를 중단했습니다: {exc}') from None
        if not signalled:
            raise ControlError('신호를 보낼 프로세스가 없습니다. 이미 종료됐을 수 있습니다.')
        name = session.root_name if session else group.root_name
        return {'message': f'{name} 트리({signalled}개 프로세스)에 SIGTERM을 보냈습니다. 자동 재시작은 하지 않습니다.'}

    def kill_stale(self, pids: object) -> dict:
        """SIGTERM the stale sessions the user saw, re-checked now.

        Only PIDs that are both in the request and still stale and killable
        are signalled, so a list that went out of date cannot hit a session
        that became active again.
        """
        if not isinstance(pids, list) or not pids or len(pids) > 50 or not all(
                isinstance(pid, int) and not isinstance(pid, bool) and pid > 1 for pid in pids):
            raise ControlError('종료할 세션 목록이 올바르지 않습니다.')
        from .processes import build_snapshot, is_stale_session, kill_block_reason
        owner = pwd.getpwnam(self.load()['owner'])
        settings = self._owner_settings()
        snapshot = build_snapshot(settings.project_roots, uid=owner.pw_uid)
        eligible = {s.root_pid: snapshot.processes[s.root_pid].start_ticks for s in snapshot.sessions
                    if is_stale_session(s, settings.stale_session_hours)
                    and not kill_block_reason(snapshot.processes.get(s.root_pid))
                    and snapshot.processes[s.root_pid].start_ticks is not None}
        done, skipped = [], []
        for pid in pids:
            if pid not in eligible:
                skipped.append(pid)
                continue
            try:
                self.kill_tree(pid, expected_start_ticks=eligible[pid], stale_only=True)
                done.append(pid)
            except ControlError:
                skipped.append(pid)
        with self._monitor_lock:
            self._monitor_cache = {}
        message = f'오래된 세션 {len(done)}개에 SIGTERM을 보냈습니다.'
        if skipped:
            message += f' {len(skipped)}개는 지금 오래된 세션이 아니거나 종료할 수 없어 건너뛰었습니다.'
        return {'message': message, 'killed': done, 'skipped': skipped}

    def summary(self) -> dict:
        """Small, cheap status for the live stream and the menu badges."""
        state = self._owner_context()['state']
        since = state.get('condition_since') if isinstance(state.get('condition_since'), dict) else {}
        disk_keys = [k for k in since if '.disk.' in k]
        # Each snapshot costs a systemctl call per service; the stream polls
        # every few seconds, so service rows are refreshed at most every 30 s.
        with self._state_lock:
            rows = self._summary_rows if (self._summary_rows is not None and time.monotonic() - self._summary_rows_at < 30) else None
        if rows is None:
            fresh_rows = self.snapshot()['services']
            with self._state_lock:
                self._summary_rows, self._summary_rows_at = fresh_rows, time.monotonic()
                rows = fresh_rows
        problems = [r for r in rows if r.get('category') == 'app' and (
            r.get('state') in ('failed', 'degraded', 'unknown', 'missing') or r.get('error')
            or r.get('drift') or (r.get('autostart') and r.get('state') != 'active')
            or (r.get('state') == 'active' and r.get('health')
                and r['health'].get('ok') is not True))]
        with self._monitor_lock:
            cached = dict(self._monitor_cache) if self._monitor_cache else {}
        return {'severity': state.get('severity', 'unknown'),
                'updated_at': state.get('updated_at'),
                'stale_after_seconds': max(60, self._owner_settings().interval_seconds * 3),
                'reasons': state.get('reasons', []),
                'disk_alerts': sorted({k.split('.disk.', 1)[-1] for k in disk_keys}),
                'disk_critical': any(k.startswith('critical.') for k in disk_keys),
                'service_problems': len(problems),
                'service_failed': any(r.get('state') == 'failed' for r in problems),
                'stale_sessions': sum(1 for r in cached.get('sessions', []) if r.get('stale')),
                'snooze_until': self.snooze_until()}

    def record_service_memory(self, retention_days: int = 14) -> None:
        """Append one per-service memory sample to ControllerDB (SQLite WAL)."""
        rows = self.snapshot()['services']
        values = {row['id']: row['memory_bytes'] for row in rows
                  if row.get('memory_bytes') is not None}
        if not values:
            return
        from .storage import ControllerDB
        generations = {row['id']: row['generation'] for row in rows if row.get('generation')}
        ControllerDB(self.registry.parent).append_service_memory(
            time.time(), values, retention_days, generations=generations)
        with self._state_lock:
            self._leaks_cache = None
            self._leaks_at = 0.0
        try:
            leaks = self.service_memory_leaks()
            self.write_shared('service-leaks.json', {'updated_at': time.time(), 'leaks': leaks})
        except (OSError, KeyError, ControlError):
            pass

    def service_memory_history(self, limit: int = 1440) -> list:
        """Chronological per-service memory samples (default: last ~24h at 1/min)."""
        from .storage import ControllerDB
        if ControllerDB.exists(self.registry.parent):
            return ControllerDB(self.registry.parent).query_service_memory(limit)
        records = []
        for path in sorted(self.registry.parent.glob('service-memory-*.jsonl'), reverse=True):
            for line in reversed(tail_lines(path, limit - len(records))):
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                services = record.get('services')
                if isinstance(record.get('timestamp'), (int, float)) and isinstance(services, dict):
                    records.append({'timestamp': record['timestamp'], 'services': services})
            if len(records) >= limit:
                break
        return list(reversed(records))

    def service_memory_leaks(self, window: int = 360) -> list[dict]:
        """Services whose memory grew steadily across the recent ~6h window."""
        if window == 360:
            with self._state_lock:
                if self._leaks_cache is not None and time.monotonic() - self._leaks_at < 60:
                    return list(self._leaks_cache)
        records = self.service_memory_history(window)
        from .trends import service_growth
        leaks = []
        if len(records) >= 180:
            names = {s['id']: s['name'] for s in self.load()['services']}
            for sid in sorted(records[-1]['services']):
                growth = service_growth(records, sid)
                if growth:
                    leaks.append({'id': sid, 'name': names.get(sid, sid), **growth})
        if window == 360:
            with self._state_lock:
                self._leaks_cache = list(leaks)
                self._leaks_at = time.monotonic()
        return leaks

    def check_health(self, probe=probe_url) -> None:
        """HTTP-probe each registered app URL; results ride on the next snapshot."""
        data = self.load()
        # Only the dashboard's own host is probed: the controller runs as root
        # and must not become a request relay to arbitrary registered hosts.
        own_host = (urlsplit(data.get('origin', '')).hostname or '').lower()
        entries = [s for s in data['services']
                   if s.get('category') == 'app' and s.get('url') and own_host
                   and not (s.get('kind') == 'systemd' and s.get('target') == paseo.UNIT)
                   and (urlsplit(s['url']).hostname or '').lower() == own_host]
        fresh = {}
        for entry in entries:
            runtime = None
            try:
                runtime = (self.unit_state(entry['target']).get('InvocationID')
                           if entry['kind'] == 'systemd' else _container_runtime(self.containers(entry['target'])))
                result = probe(entry['url'])
            except Exception as exc:
                # Isolate each app, including malformed HTTP replies. Never keep
                # yesterday's success or expose raw command/protocol diagnostics.
                result = {'ok': False, 'status': None, 'checked_at': time.time(),
                          'error': f'HTTP 검사 실패 ({type(exc).__name__})'}
            result.update(url=entry['url'], _runtime=runtime)
            fresh[entry['id']] = result
        with self._state_lock:
            self._health = fresh
        self._invalidate_snapshot()

    def check_paseo_health(self) -> None:
        """Probe in its own sampler; never block HTTP checks or restart an app."""
        entries = self.load()['services']
        registered = any(s.get('kind') == 'systemd' and s.get('target') == paseo.UNIT for s in entries)
        state = self.unit_state(paseo.UNIT) if registered else {}
        if state.get('ActiveState') != 'active':
            with self._state_lock:
                self._paseo_health = None
                self._paseo_invocation = None
        else:
            invocation = state.get('InvocationID')
            with self._state_lock:
                if self._paseo_invocation != invocation:
                    self._paseo_health = None
                    self._paseo_invocation = invocation
            try:
                probed = paseo.normalize(self._owner_read('paseo-health'))
            except (OSError, ValueError, ControlError, subprocess.TimeoutExpired):
                probed = paseo.normalize(None)
            with self._state_lock:
                self._paseo_invocation = invocation
                self._paseo_health = probed
        self._invalidate_snapshot()

    def paseo_health_loop(self, interval: float = 60.0, stop: threading.Event | None = None) -> None:
        while stop is None or not stop.is_set():
            try:
                self.check_paseo_health()
            except Exception as exc:
                print(f'paseo health check error={type(exc).__name__}', flush=True)
            if stop is not None:
                stop.wait(interval)
            else:
                time.sleep(interval)

    def docker_df(self) -> dict:
        """Read-only `docker system df`; cached because it walks image layers."""
        with self._state_lock:
            if self._docker_df_cache is not None and time.monotonic() - self._docker_df_at < 300:
                return self._docker_df_cache
        if self.unit_state('docker.service').get('ActiveState') != 'active':
            return {'available': False, 'error': 'Docker가 중지되어 있습니다.', 'rows': []}
        output = self.run('docker', 'system', 'df', '--format', '{{json .}}', timeout=60)
        rows = []
        for line in output.splitlines():
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict) and isinstance(item.get('Type'), str):
                rows.append({key: str(item.get(key, '')) for key in
                             ('Type', 'TotalCount', 'Active', 'Size', 'Reclaimable')})
        result = {'available': True, 'rows': rows, 'checked_at': time.time()}
        with self._state_lock:
            self._docker_df_cache, self._docker_df_at = result, time.monotonic()
        return result

    def service_memory_loop(self, interval: float = 60.0, stop: threading.Event | None = None) -> None:
        """Background sampler so the dashboard can draw per-service memory trends."""
        while stop is None or not stop.is_set():
            try:
                self.record_service_memory(self._owner_settings().retention_days)
            except Exception as exc:
                print(f'service memory sample error={type(exc).__name__}: {exc}', flush=True)
            try:
                self.check_health()
            except Exception as exc:
                print(f'service health check error={type(exc).__name__}: {exc}', flush=True)
            if stop is not None:
                stop.wait(interval)
            else:
                time.sleep(interval)

    @staticmethod
    def _session_row(row, snapshot, settings) -> dict:
        """Attach the server's stale/killable judgment so clients do not re-derive it."""
        from .processes import is_stale_session, kill_block_reason
        data = row.to_dict()
        data['stale'] = is_stale_session(row, settings.stale_session_hours)
        reason = kill_block_reason(snapshot.processes.get(row.root_pid))
        data['killable'] = not reason
        if reason:
            data['kill_block_reason'] = reason
        from .identity import describe_target
        data['identity'] = describe_target(snapshot, row.root_pid)
        return data

    @staticmethod
    def _mcp_row(row, snapshot) -> dict:
        from .processes import kill_block_reason
        data = row.to_dict()
        reason = kill_block_reason(snapshot.processes.get(row.root_pid))
        data['killable'] = not reason
        if reason:
            data['kill_block_reason'] = reason
        from .identity import describe_target
        data['identity'] = describe_target(snapshot, row.root_pid)
        return data

    def monitor(self, force: bool = False) -> dict:
        # Browser polling must never call daemon.sample(), which saves notification state.
        with self._monitor_lock:
            now = time.monotonic()
            if self._monitor_cache and now - self._monitor_at < (5 if force else 30):
                return self._monitor_cache
            from .metrics import read_system_metrics
            from .processes import apply_cpu_rates, build_snapshot
            owner = pwd.getpwnam(self.load()['owner'])
            settings = self._owner_settings()
            state = self._owner_context()['state']
            snapshot = build_snapshot(settings.project_roots, uid=owner.pw_uid)
            apply_cpu_rates(snapshot, state.get('cpu_jiffies', {}), time.time(),
                            os.sysconf('SC_CLK_TCK'), max_interval=2 * settings.interval_seconds)
            metrics = state.get('metrics') or read_system_metrics().to_dict()
            top_other = sorted(
                (p for pid, p in snapshot.processes.items()
                 if pid not in snapshot.root_for_pid),
                key=lambda p: p.rss_kib, reverse=True,
            )[:10]
            thresholds = {key: getattr(settings, key) for key in (
                'warning_available_gib', 'critical_available_gib',
                'warning_psi_some_avg60', 'critical_psi_full_avg60',
                'warning_swap_out_mib_per_minute',
                'warning_disk_free_percent', 'critical_disk_free_percent',
                'warning_host_available_gib', 'critical_host_available_gib',
                'host_ram_pressure_commit_percent')}
            result = {'collected_at': time.time(), 'daemon_updated_at': state.get('updated_at'),
                      'stale_after_seconds': max(60, settings.interval_seconds * 3),
                      'metrics': metrics, 'severity': state.get('severity', 'unknown'),
                      'thresholds': thresholds,
                      'reasons': state.get('reasons', []), 'observations': state.get('observations', []),
                      'pending_reasons': state.get('pending_reasons', []),
                      'top': [row.to_dict() for row in snapshot.project_usage],
                      'sessions': [self._session_row(row, snapshot, settings)
                                  for row in snapshot.sessions],
                      'mcp': [self._mcp_row(row, snapshot) for row in snapshot.mcp_groups],
                      'mcp_count': snapshot.mcp_count, 'mcp_process_count': snapshot.mcp_process_count,
                      'mcp_rss_kib': snapshot.mcp_rss_kib, 'stale_session_hours': settings.stale_session_hours,
                      'top_other': [{'pid': p.pid, 'name': p.name, 'rss_kib': p.rss_kib,
                                     'swap_kib': p.swap_kib, 'age_seconds': p.age_seconds}
                                    for p in top_other],
                      'leaks': self.service_memory_leaks(),
                      'process_trends': state.get('process_trends'),
                      'memory_diagnosis': state.get('memory_diagnosis'),
                      'snooze_until': self.snooze_until(),
                      'alerts': {'channels': self._owner_context()['channels'],
                                 'channel_errors': (state.get('last_channel_errors')
                                                    if isinstance(state.get('last_channel_errors'), dict) else {}),
                                 'email_heartbeat_enabled': settings.email_heartbeat_enabled,
                                 'last_alert': state.get('last_alert'), 'last_email_status': state.get('last_email_status'),
                                 'gmail_policy': (
                                     {**state['gmail_policy_summary'], 'daily_limit': settings.email_daily_limit}
                                     if isinstance(state.get('gmail_policy_summary'), dict)
                                     else None
                                 )}}
            self._monitor_cache, self._monitor_at = result, now
            return result

    def _owner_read(self, operation: str, args: dict | None = None):
        from .owner_worker import ResidentOwnerWorker
        owner = pwd.getpwnam(self.load()['owner'])
        # Isolate potentially slow probes (paseo-health, forced disk scan) on a dedicated worker
        # so fast summary/monitor/history/incidents reads never block or lose their cache on timeout.
        is_slow = operation == 'paseo-health' or (operation == 'disks' and isinstance(args, dict) and args.get('force') is True)
        worker_attr, uid_attr = ('_slow_worker', '_slow_worker_uid') if is_slow else ('_owner_worker', '_owner_worker_uid')
        with self._worker_lock:
            current = getattr(self, worker_attr)
            current_uid = getattr(self, uid_attr)
            if current is None or current_uid != owner.pw_uid:
                if current is not None:
                    current.close()
                current = ResidentOwnerWorker(owner)
                setattr(self, worker_attr, current)
                setattr(self, uid_attr, owner.pw_uid)
            worker = current
        try:
            return worker.call(operation, args)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise ControlError(f'소유자 데이터 읽기 실패: {type(exc).__name__}') from None

    def _owner_context(self):
        with self._owner_lock:
            if self._owner_cache is None or time.monotonic() - self._owner_at >= 2:
                self._owner_cache = self._owner_read('context')
                self._owner_at = time.monotonic()
            return self._owner_cache

    def _owner_settings(self):
        """Reconstruct settings without reading any owner-controlled path as root."""
        from .config import Settings
        values = dict(self._owner_context()['settings'])
        values['config_path'] = Path(values['config_path'])
        values['secrets_path'] = Path(values['secrets_path'])
        return Settings(**values)

    def _cached_owner_history(self, key, operation, args=None, ttl=60):
        with self._history_lock:
            cached = self._history_cache.get(key)
            if cached is not None and time.monotonic() - cached[0] < ttl:
                return cached[1]
        result = self._owner_read(operation, args)
        with self._history_lock:
            self._history_cache[key] = (time.monotonic(), result)
        return result

    @staticmethod
    def _history_ttl(key: str) -> int:
        """7d/14d use 30/60-minute buckets and take seconds to rebuild from
        days of JSONL; 5 minutes of reuse is invisible at that resolution."""
        from .history import HISTORY_RANGES
        if key == '10m':
            return 4
        return 300 if HISTORY_RANGES[key][1] >= 1800 else 60

    def history(self, range_key: str = '3h') -> list:
        from .history import HISTORY_RANGES
        key = range_key if range_key in HISTORY_RANGES else '3h'
        return self._cached_owner_history(key, 'history', {'range': key}, ttl=self._history_ttl(key))

    def attribution(self, range_key: str = '3h') -> dict:
        from .history import HISTORY_RANGES
        key = range_key if range_key in HISTORY_RANGES else '3h'
        return self._cached_owner_history('attribution:' + key, 'attribution', {'range': key},
                                          ttl=self._history_ttl(key))

    def session_history(self, days: int = 7) -> list:
        return self._cached_owner_history('sessions', 'session-history', ttl=120)

    def alert_episodes(self, gap_seconds: int = 1800) -> dict:
        return self._cached_owner_history('alerts', 'alerts', ttl=300)

    def incidents(self, identifier=None):
        from .incidents import IDENTIFIER
        if identifier is not None and not IDENTIFIER.fullmatch(str(identifier)):
            raise ControlError('경보 식별자가 올바르지 않습니다.')
        store = self._owner_read('incidents', {'id': identifier})
        observed = store.get('updated_at', 0)
        store['stale'] = not observed or not 0 <= time.time() - observed <= max(60, self._owner_settings().interval_seconds * 3)
        decisions = self.read_shared('incident-decisions.json')
        for row in store['incidents']:
            row['decision'] = decisions.get(row['id'], {})
        if identifier is not None:
            row = next((r for r in store['incidents'] if r['id'] == identifier), None)
            if row is None:
                raise ControlError('경보 기록이 없거나 보관 기간이 지났습니다. 다른 대상에 연결하지 않습니다.', code='incident_not_found')
            return {'incident': row, 'stale': store['stale'], 'updated_at': observed,
                    'delivery_unavailable': store.get('delivery_unavailable', False)}
        from .incidents import incidents_reason_summary_7d
        store['reasons_7d'] = incidents_reason_summary_7d(store['incidents'])
        return store

    def incident_decision(self, identifier, choice, minutes, actor):
        if choice not in ('acknowledge', 'defer', 'resume'):
            raise ControlError('경보 대응을 다시 선택하세요.')
        if choice == 'defer' and (type(minutes) is not int or minutes not in (30, 60, 240, 480)):
            raise ControlError('재확인 시간을 다시 선택하세요.')
        with self.mutation():
            row = self.incidents(identifier)['incident']
            if row['state'] == 'resolved':
                raise ControlError('이미 해소된 경보입니다. 최신 상태를 확인하세요.')
            now = time.time()
            decisions = self.read_shared('incident-decisions.json')
            decisions = {k: v for k, v in decisions.items() if now - v.get('at', 0) < 30 * 86400}
            if identifier not in decisions and len(decisions) >= 256:
                oldest = min(decisions, key=lambda k: decisions[k].get('at', 0))
                decisions.pop(oldest)
            decisions[identifier] = {'choice': choice, 'at': now, 'until': now + minutes * 60 if choice == 'defer' else 0,
                                     'severity': row['severity'], 'revision': row['revision'], 'actor': str(actor)[:160]}
            self.write_shared('incident-decisions.json', decisions)
        return {'message': '이 경보의 대응 상태를 저장했습니다. 새 경보와 위험도 상승은 계속 알립니다.'}

    def _action_snapshot(self, target_id=None):
        from .identity import process_identity, boot_id, describe_target
        from .processes import build_snapshot, descendants_of
        from .incidents import IDENTIFIER
        if target_id is not None and not IDENTIFIER.fullmatch(str(target_id)):
            raise ControlError('대상 식별자가 올바르지 않습니다.')
        owner = pwd.getpwnam(self.load()['owner'])
        snapshot = build_snapshot(self._owner_settings().project_roots, uid=owner.pw_uid)
        pid, metadata = None, {}
        if target_id is not None:
            boot = boot_id()
            roots = {s.root_pid for s in [*snapshot.sessions, *snapshot.mcp_groups]}
            pid = next((p for p in roots if process_identity(snapshot.processes[p], boot) == target_id), None)
            if pid is None:
                raise ControlError('대상이 종료됐거나 신원이 변경됐습니다. 이전 대상을 다시 조치하지 않습니다.', code='target_not_found')
            members = descendants_of(pid, snapshot.processes)
            try:
                metadata = self._owner_read('task-metadata', {'pids': [p.pid for p in members[:512]]})
            except ControlError:
                metadata = {}
        return snapshot, pid, metadata, owner

    def target_detail(self, identifier):
        from .identity import describe_target, process_identity, tool_label
        from .processes import descendants_of
        snapshot, pid, metadata, _owner = self._action_snapshot(identifier)
        result = describe_target(snapshot, pid, metadata)
        descendants = descendants_of(pid, snapshot.processes)
        members = {p.pid for p in descendants}
        groups = [g for g in snapshot.mcp_groups if g.root_pid in members]
        result['tools_total'] = len(groups)
        result['tools'] = [{ 'id': process_identity(snapshot.processes[g.root_pid]), 'root_pid': g.root_pid,
                            'name': tool_label(descendants_of(g.root_pid, snapshot.processes)), 'project': g.project, 'rss_kib': g.rss_kib,
                            'age_seconds': g.age_seconds,
                            'process_count': g.process_count}
                           for g in groups[:64]]
        top_children = sorted(descendants, key=lambda p: p.rss_kib, reverse=True)[:32]
        result['children'] = [
            {'pid': p.pid, 'ppid': p.ppid, 'name': p.name, 'rss_kib': p.rss_kib,
             'swap_kib': p.swap_kib, 'state': p.state, 'age_seconds': p.age_seconds}
            for p in top_children
        ]
        result['observed_at'] = time.time()
        return result

    def action_operation(self, operation, identifier, actor):
        from .actions import Actions
        from .incidents import IDENTIFIER
        from .processes import process_start_ticks
        if not IDENTIFIER.fullmatch(str(identifier)):
            raise ControlError('조치 식별자가 올바르지 않습니다.')
        actions = Actions(self.registry.parent / 'actions.json')
        if operation == 'status':
            record = actions.load().get(identifier)
            if record and record.get('actor') == actor and record['status'] == 'executing':
                if record.get('execution_owner') == [os.getpid(), process_start_ticks(os.getpid())]:
                    result = actions.public(record)
                    if time.time() - record.get('progress_at', 0) > 30:
                        result.update(status='unknown', message='처리 진행을 확인하지 못했습니다. 중복 실행하지 말고 대상 상태를 확인하세요.')
                    return result
        with self.mutation():
            try:
                if operation == 'preview':
                    snapshot, pid, metadata, _owner = self._action_snapshot(identifier)
                    return actions.preview(snapshot, pid, metadata, actor)
                if operation == 'execute':
                    records = actions.load()
                    record = records.get(identifier)
                    if not record or record.get('actor') != actor:
                        raise ControlError('조치 기록을 찾을 수 없습니다.', code='action_not_found')
                    if record['status'] != 'preview':
                        snapshot, _, _, _ = self._action_snapshot()
                        return actions.status(identifier, snapshot, actor)
                    try:
                        snapshot, _pid, metadata, owner = self._action_snapshot(record['target']['id'])
                    except ControlError:
                        snapshot, _, metadata, owner = self._action_snapshot()
                    return actions.execute(identifier, snapshot, metadata, actor, owner.pw_uid)
                if operation == 'escalate':
                    records = actions.load()
                    record = records.get(identifier)
                    if not record or record.get('actor') != actor:
                        raise ControlError('조치 기록을 찾을 수 없습니다.', code='action_not_found')
                    snapshot, _, _, owner = self._action_snapshot()
                    return actions.escalate(identifier, snapshot, actor, owner.pw_uid)
                snapshot, _, _, _ = self._action_snapshot()
                return actions.status(identifier, snapshot, actor)
            except ValueError as exc:
                # These modules return controlled diagnostic messages, not command output.
                raise ControlError('조치 확인에 실패했습니다. 대상 정보와 기존 조치 결과를 다시 확인하세요.', code='action_unavailable') from None

    def disks(self, force: bool = False) -> dict:
        if force:
            result = self._owner_read('disks', {'force': True})
            with self._history_lock:
                self._history_cache['disks'] = (time.monotonic(), result)
            return result
        return self._cached_owner_history('disks', 'disks', ttl=60)

    def simulate(self, changes: object = None, days: object = 14) -> dict:
        if changes is None:
            changes = {}
        if not isinstance(changes, dict) or len(changes) > 64:
            raise ControlError('시뮬레이션 설정 형식이 올바르지 않습니다.')
        if type(days) is not int or not 1 <= days <= 90:
            raise ControlError('시뮬레이션 일수는 1~90 사이여야 합니다.')
        from .config import CONFIG_RULES, coerce_config_value, validate_batch_relations
        typed: dict[str, object] = {}
        try:
            for key, value in changes.items():
                if not isinstance(key, str) or key not in CONFIG_RULES:
                    raise ValueError(f'{key}: 알 수 없는 설정 키입니다.')
                typed[key] = coerce_config_value(key, value)
            if typed:
                validate_batch_relations(self._owner_settings(), typed)
        except ValueError as exc:
            raise ControlError(str(exc)) from None
        return self._owner_read('simulate', {'changes': typed, 'days': days})

    def settings_info(self) -> dict:
        result = self._owner_read('settings')
        result['config_request'] = self.config_request_status()
        return result

    def support_bundle(self) -> dict:
        from .support_bundle import build_support_bundle
        from .storage import ControllerDB
        settings_data = self.settings_info()
        state = self._owner_context().get('state') or {}
        try:
            incidents = self.incidents().get('incidents', [])
        except ControlError:
            incidents = []
        try:
            services = self.snapshot().get('services', [])
        except ControlError:
            services = []
        audit_rows = (
            ControllerDB(self.registry.parent).query_audit(30)
            if ControllerDB.exists(self.registry.parent) else []
        )
        return build_support_bundle(
            settings_info=settings_data,
            state=state,
            incidents=incidents,
            services=services,
            audit=audit_rows,
            leaks=self.service_memory_leaks(),
        )

    def audit(self, request: dict, uid: int, error: str = '', result: object = None) -> None:
        # Record identifiers and outcome only; never persist logs, commands, or secrets.
        record = {'time': datetime.now(timezone.utc).isoformat(), 'uid': uid,
                  'actor': str(request.get('actor', ''))[:160], 'op': request.get('op'),
                  'id': request.get('id', request.get('key', request.get('pid', ''))), 'action': request.get('action', ''),
                  'ok': not error, 'error': error[:1000]}
        # What a bulk or settings operation actually targeted: snooze length,
        # requested and signalled PIDs, the changed key and value.
        detail = {k: request[k] for k in ('minutes', 'pids', 'value') if k in request}
        if isinstance(result, dict) and isinstance(result.get('killed'), list):
            detail['killed'] = result['killed']
        if request.get('op') in ('action-preview', 'action-execute', 'action-escalate') and isinstance(result, dict):
            detail.update(operation_id=result.get('id'), status=result.get('status'),
                          signalled=result.get('signalled', []),
                          escalated_pids=result.get('escalated_pids', []))
        if request.get('op') == 'config-batch':
            if isinstance(request.get('changes'), dict):
                detail['changes'] = list(request['changes'].keys())
            if isinstance(request.get('disk_thresholds'), dict):
                detail['disk_thresholds'] = list(request['disk_thresholds'].keys())
        if request.get('op') == 'incident-decision':
            detail['choice'] = request.get('choice')
        if detail:
            record['detail'] = json.loads(json.dumps(detail, default=str))
        from .storage import ControllerDB
        ControllerDB(self.registry.parent).append_audit(record)

    def dispatch(self, request: dict, uid: int, web_uid: int) -> object:
        if not isinstance(request, dict):
            raise ControlError('잘못된 요청입니다.')
        op = request.get('op')
        if op == 'incidents':
            return self.incidents(request.get('id'))
        if op == 'target-detail':
            return self.target_detail(request.get('id'))
        if op in ('action-preview', 'action-execute', 'action-escalate', 'action-status'):
            try:
                if op == 'action-escalate' and request.get('confirmed') is not True:
                    raise ControlError('강제 종료(SIGKILL)는 2단계 확인이 필요합니다.')
                result = self.action_operation(op.removeprefix('action-'), request.get('id'), str(request.get('actor', '')))
            except Exception as exc:
                if op != 'action-status':
                    self.audit(request, uid, str(exc))
                raise
            if op != 'action-status':
                error = '종료 요청 미실행 또는 일부 처리 실패' if result.get('status') in ('rejected', 'partial', 'unknown', 'expired') else ''
                self.audit(request, uid, error=error, result=result)
            return result
        if op == 'incident-decision':
            try:
                result = self.incident_decision(request.get('id'), request.get('choice'), request.get('minutes'), request.get('actor', ''))
            except Exception as exc:
                self.audit(request, uid, str(exc))
                raise
            self.audit(request, uid, result=result)
            return result
        if op == 'list':
            return self.snapshot()
        if op == 'discover':
            registered = {s['key'] for s in self.load()['services']}
            return [c for c in self.discover() if c['key'] not in registered]
        if op == 'monitor':
            return self.monitor(request.get('force') is True)
        if op == 'history':
            return self.history(str(request.get('range', '3h')))
        if op == 'history-detail':
            from .investigation import validate_detail
            try:
                args = validate_detail({k: v for k, v in request.items() if k != 'op'})
            except ValueError as exc:
                raise ControlError(str(exc)) from None
            return self._owner_read('history-detail', args)
        if op == 'alerts':
            return self.alert_episodes()
        if op == 'attribution':
            return self.attribution(str(request.get('range', '3h')))
        if op == 'session-history':
            return self.session_history()
        if op == 'disks':
            return self.disks(request.get('force') is True)
        if op == 'service-memory':
            from .history import downsample_service_memory
            return downsample_service_memory(self.service_memory_history())
        if op == 'settings':
            return self.settings_info()
        if op == 'simulate':
            return self.simulate(request.get('changes'), request.get('days', 14))
        if op == 'support-bundle':
            return self.support_bundle()
        if op == 'config-request':
            return self.config_request_status(request.get('id'))
        if op == 'docker-df':
            return self.docker_df()
        if op == 'summary':
            return self.summary()
        if op == 'push-key':
            return self.push_key()
        if op == 'push-status':
            return self.push_status(request.get('subscription'))
        if op == 'push-devices':
            return self.push_devices()
        if op == 'audit':
            from .storage import ControllerDB
            if ControllerDB.exists(self.registry.parent):
                return ControllerDB(self.registry.parent).query_audit(100)
            records = []
            for line in tail_lines(self.registry.parent / 'audit.jsonl', 50):
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
            return records
        if op == 'logs':
            return self.logs(
                str(request.get('id', '')),
                request.get('lines', 80),
                container=request.get('container'),
                since=request.get('since'),
            )
        try:
            if op == 'register':
                result = self.register(str(request.get('key', '')), request.get('name'), request.get('url'))
            elif op == 'service-update':
                result = self.update_service(str(request.get('id', '')), request.get('name'), request.get('url'))
            elif op == 'action':
                result = self.act(str(request.get('id', '')), str(request.get('action', '')),
                                  request.get('confirmed') is True, 'web' if uid == web_uid else 'cli')
            elif op == 'kill':
                if uid == web_uid:
                    raise ControlError('종료 영향 미리보기를 다시 열어 확인하세요.', code='preview_required')
                if request.get('confirmed') is not True:
                    raise ControlError('세션·MCP 종료에는 확인이 필요합니다.')
                try:
                    pid = int(request.get('pid', 0))
                except (TypeError, ValueError):
                    pid = 0
                result = self.kill_tree(pid)
            elif op == 'snooze':
                result = self.snooze(request.get('minutes'), str(request.get('actor', '')))
            elif op == 'push-subscribe':
                result = self.push_subscribe(request.get('subscription'), request.get('label'))
            elif op == 'push-unsubscribe':
                result = self.push_unsubscribe(request.get('endpoint'))
            elif op == 'push-delete':
                result = self.push_delete_device(request.get('id'))
            elif op == 'push-test':
                result = self.push_test()
            elif op == 'push-test-device':
                result = self.push_test_device(request.get('id'))
            elif op == 'config-change':
                result = self.request_config_change(request.get('key'), request.get('value'),
                                                    str(request.get('actor', '')))
            elif op == 'config-batch':
                result = self.request_config_batch(request.get('changes'), request.get('disk_thresholds'),
                                                   str(request.get('actor', '')))
            elif op == 'kill-stale':
                if uid == web_uid:
                    raise ControlError('대상을 개별 확인한 뒤 종료하세요.', code='preview_required')
                if request.get('confirmed') is not True:
                    raise ControlError('세션 종료에는 확인이 필요합니다.')
                result = self.kill_stale(request.get('pids'))
            elif op == 'restore':
                if uid == web_uid:
                    raise ControlError('복구는 PC의 wrg services 터미널에서 실행하세요.')
                if not request.get('dry_run') and request.get('confirmed') is not True:
                    raise ControlError('컨테이너를 시작·중지합니다. --dry-run으로 확인 뒤 --confirm을 붙여 실행하세요.')
                result = self.restore(request.get('dry_run') is True)
            else:
                raise ControlError('지원하지 않는 요청입니다.')
        except Exception as exc:
            self.audit(request, uid, str(exc))
            raise
        self.audit(request, uid, result=result)
        return result


class ControlServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, path: str, controller: Controller, owner_uid: int, web_uid: int):
        self.controller = controller
        self.allowed_uids = {0, owner_uid, web_uid}
        self.web_uid = web_uid
        super().__init__(path, ControlHandler)


class ControlHandler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(10)
        _, uid, _ = struct.unpack('3i', self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        try:
            if uid not in self.server.allowed_uids:
                raise ControlError('이 사용자는 서비스 관리 권한이 없습니다.')
            raw = self.rfile.readline(32769)
            if len(raw) > 32768 or not raw.endswith(b'\n'):
                raise ControlError('요청 크기 제한을 초과했습니다.')
            result = self.server.controller.dispatch(json.loads(raw), uid, self.server.web_uid)
            payload = {'ok': True, 'data': result}
        except ControlError as exc:
            payload = {'ok': False, 'error': str(exc)}
            from .services import ERROR_STATUSES
            code = getattr(exc, 'code', '')
            if code in ERROR_STATUSES:
                payload['code'] = code
        except subprocess.TimeoutExpired:
            print('controller request timed out', file=sys.stderr, flush=True)
            payload = {'ok': False, 'error': '요청 처리 시간이 초과됐습니다. 서비스 제어 로그를 확인하세요.'}
        except (ValueError, OSError) as exc:
            print(f'controller request error={type(exc).__name__}', file=sys.stderr, flush=True)
            payload = {'ok': False, 'error': '서비스 관리 요청을 처리하지 못했습니다. 관리자 서비스 로그를 확인하세요.'}
        except Exception:
            import traceback
            traceback.print_exc()
            payload = {'ok': False, 'error': '서비스 관리 내부 오류입니다. 관리자 서비스 로그를 확인하세요.'}
        try:
            self.wfile.write(json.dumps(payload, ensure_ascii=False).encode() + b'\n')
        except (BrokenPipeError, ConnectionResetError):
            pass


def main() -> int:
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=('serve', 'restore', 'init'))
    parser.add_argument('--owner')
    parser.add_argument('--origin')
    args = parser.parse_args()
    controller = Controller()
    if args.mode == 'init':
        if not args.origin or not args.owner:
            parser.error('--owner and --origin are required for init')
        controller.init(args.owner, args.origin)
    elif args.mode == 'restore':
        try:
            print(controller.restore(wait=True)['message'])
        except ControlError as exc:
            print(f'복구 실패: {exc}', file=sys.stderr)
            return 1
    else:
        owner = pwd.getpwnam(controller.load()['owner'])
        web = pwd.getpwnam('wrg-web')
        path = Path(SOCKET)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        with ControlServer(SOCKET, controller, owner.pw_uid, web.pw_uid) as server:
            os.chown(path, owner.pw_uid, web.pw_gid)
            os.chmod(path, 0o660)
            sampler_stop = threading.Event()
            threading.Thread(target=controller.service_memory_loop,
                             kwargs={'stop': sampler_stop}, daemon=True).start()
            threading.Thread(target=controller.paseo_health_loop,
                             kwargs={'stop': sampler_stop}, daemon=True).start()

            def _request_shutdown(_signum, _frame):
                sampler_stop.set()
                threading.Thread(target=server.shutdown, daemon=True).start()

            signal.signal(signal.SIGTERM, _request_shutdown)
            signal.signal(signal.SIGINT, _request_shutdown)
            try:
                server.serve_forever()
            finally:
                sampler_stop.set()
                controller.close()
                path.unlink(missing_ok=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
