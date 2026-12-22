"""Single bounded notification worker. Sampling never waits on a remote transport."""
from __future__ import annotations
from datetime import datetime
import hashlib
import json
from pathlib import Path
import threading
import time

from .incidents import atomic_write, incident_digest_message, incident_message, read_store
from .notifications import Notifier, NotificationResult
from .safe_read import read_text

# Periodic stamp for clock-rollback detection; 1h avoids 1,440 idle fsyncs/day.
LEDGER_STAMP_SECONDS = 3600
_MAX_BUFFER_ITEMS = 64


def read_json(path: Path, default):
    try:
        return json.loads(read_text(path, max_bytes=8 * 1024 * 1024))
    except FileNotFoundError:
        return default


def _quarantine_corrupt(path: Path, now: float) -> None:
    """Move a corrupt delivery ledger aside so notifications can resume cleanly."""
    import os
    import secrets
    target = path.with_name(f'{path.stem}.damaged-{int(now)}-{secrets.token_hex(3)}.json')
    try:
        os.replace(path, target)
        print(f'delivery store {path.name} was corrupt; quarantined as {target.name}', flush=True)
    except OSError:
        pass


def read_json_safe(path: Path, default, *, now: float | None = None, quarantine: bool = False):
    try:
        return json.loads(read_text(path, max_bytes=8 * 1024 * 1024))
    except FileNotFoundError:
        return default
    except (ValueError, UnicodeDecodeError):
        if quarantine:
            _quarantine_corrupt(path, time.time() if now is None else now)
        return default


def failure_reason(detail: str) -> str:
    """Short, single-line cause for the ledger and journal.

    Channel senders already limit their detail to status codes, exception type
    names and cleaned PowerShell error lines; recipients and secrets never
    reach this value.
    """
    text = ' '.join(str(detail).split())
    return ''.join(char for char in text if char.isprintable())[:200]


def destination_id(channel: str, value: str = '') -> str:
    return channel + ':' + hashlib.sha256(value.encode()).hexdigest()[:16]


def _local_day(now: float) -> str:
    return datetime.fromtimestamp(now).astimezone().strftime('%Y-%m-%d')


def _is_emergency_breakthrough(row: dict) -> bool:
    """Critical events with immediate data-loss risk that may break through quiet hours."""
    if row.get('state') != 'active' or row.get('severity') != 'critical':
        return False
    key = str(row.get('key') or '')
    return key.startswith(('oom_kill:', 'available_ram:'))


def merge_delivery_summary(state: dict, state_path: Path) -> dict:
    """Present the new worker's outcomes without letting it write the sampler's state.json."""
    ledger = read_json(state_path / 'delivery.json', None)
    scheduled = read_json(state_path / 'scheduled-delivery.json', {})
    if ledger is None and not scheduled:
        return state
    latest = {}
    mail = []
    for event in (ledger or {}).get('events', {}).values():
        for key, row in event.get('destinations', {}).items():
            if row['channel'] == 'gmail':
                mail.append(row)
            if row.get('attempted_at', 0) >= latest.get(key, {}).get('attempted_at', 0):
                latest[key] = row
    state = dict(state)
    errors = {}
    for row in latest.values():
        if row['status'] in ('retry', 'failed', 'unknown', 'sending'):
            errors[row['channel']] = '일부 전달 실패 또는 접수 여부 미확인 · 경보 상세에서 기기별 상태를 확인하세요.'
    if scheduled.get('status') in ('failed', 'unknown'):
        detail = ('정기 이메일 전송 실패.' if scheduled['status'] == 'failed' else
                  '정기 이메일 접수 여부 미확인. 중복 발송을 피하기 위해 자동 재전송하지 않습니다.')
        errors['gmail'] = (errors.get('gmail', '') + ' ' + detail).strip()
    state['last_channel_errors'] = errors
    state['last_alert'] = max([state.get('last_alert', 0)] + [r.get('attempted_at', 0) for r in latest.values()])
    attempted, succeeded = _scheduled_times(scheduled)
    state['last_email_status'] = max([state.get('last_email_status', 0), attempted]
                                    + [r.get('attempted_at', 0) for r in mail])
    state['last_email_success'] = max([state.get('last_email_success', 0), succeeded]
                                     + [r.get('finished_at', 0) for r in mail if r['status'] == 'accepted'])
    if scheduled.get('slot'):
        state['last_email_hour_slot'] = scheduled['slot']
    policy = (ledger or {}).get('gmail_policy')
    if isinstance(policy, dict):
        state['gmail_policy_summary'] = {
            'day': policy.get('day', ''),
            'sent_count': int(policy.get('sent_count', 0) or 0),
            'buffered_count': len(policy.get('buffer') or []),
            'last_alert_sent_at': float(policy.get('last_alert_sent_at', 0) or 0),
        }
    return state


def _scheduled_times(record):
    """Read both durable timestamps and the previous single-slot format."""
    attempted = max(record.get('last_attempt_at', 0),
                    record.get('attempted_at', 0) if record.get('status') != 'skipped' else 0)
    succeeded = max(record.get('last_success_at', 0),
                    record.get('finished_at', 0) if record.get('status') == 'accepted' else 0)
    return attempted, succeeded


def _stat_sig(path: Path) -> tuple[int, int]:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return (0, 0)


class Delivery:
    def __init__(self, settings, shared: Path, *, clock=time.time):
        self.settings = settings
        self.shared = shared
        self.clock = clock
        self.path = settings.state_path / 'delivery.json'
        self._next_wake_at: float = 0.0

    def destinations(self, notifier):
        from .webpush import load_json, SUBSCRIPTIONS_FILE, gone_endpoints
        destinations = {}
        if self.settings.gmail_enabled:
            recipients = [x.strip() for x in notifier.secrets.get('gmail_to', '').split(',') if x.strip()][:32]
            for index, recipient in enumerate(recipients):
                destinations[destination_id('gmail', recipient)] = {'channel': 'gmail', 'label': f'Gmail 수신처 {index + 1}', 'recipient': recipient}
        if self.settings.push_enabled:
            gone = gone_endpoints(self.settings.state_path)
            subscriptions = load_json(self.shared / SUBSCRIPTIONS_FILE, [])
            for index, subscription in enumerate(subscriptions[:10] if isinstance(subscriptions, list) else []):
                if not isinstance(subscription, dict) or not isinstance(subscription.get('endpoint'), str):
                    continue
                endpoint = subscription['endpoint']
                if endpoint not in gone:
                    destinations[destination_id('push', endpoint)] = {'channel': 'push', 'label': str(subscription.get('label') or f'푸시 기기 {index + 1}')[:40], 'subscription': subscription}
        for channel, enabled in (('windows_toast', self.settings.windows_toast_enabled),
                                 ('discord', self.settings.discord_enabled), ('webhook', self.settings.webhook_enabled)):
            if enabled:
                destinations[destination_id(channel)] = {'channel': channel, 'label': channel}
        return destinations

    def send(self, destination, row, notifier, origin):
        from . import webpush
        if row.get('_digest_items') is not None:
            title, body, rich = incident_digest_message(
                row['_digest_items'],
                origin,
                mode=str(row.get('_digest_mode') or 'burst'),
                cap_reached=bool(row.get('_cap_reached')),
                daily_limit=int(row.get('_daily_limit') or 0),
            )
            severity = row.get('severity') or 'warning'
            notifier.secrets = dict(notifier.secrets, gmail_to=destination['recipient'])
            return notifier._send_gmail(title, body, severity, rich)
        title, body, rich = incident_message(row, origin)
        if row.get('_cap_reached') and row.get('_daily_limit'):
            cap_note = (f"\n\n오늘 Gmail 경보 메일 일일 상한({row['_daily_limit']}통)에 도달했습니다. "
                        "오늘 추가 경보는 대시보드와 푸시/토스트로 계속 알림되며 추가 메일은 발송하지 않습니다.")
            body += cap_note
            rich = rich.replace('</body>', f"<p style='color:#92400e'>{cap_note.strip()}</p></body>")
        channel = destination['channel']
        severity = 'recovery' if row['state'] == 'resolved' else row['severity']
        if channel == 'gmail':
            notifier.secrets = dict(notifier.secrets, gmail_to=destination['recipient'])
            return notifier._send_gmail(title, body, severity, rich)
        if channel == 'push':
            subscription = destination['subscription']
            vapid = webpush.load_json(self.shared / webpush.VAPID_FILE, {})
            payload = {'title': title[:120], 'body': ' '.join(body.split())[:280], 'severity': severity,
                       'tag': 'wrg-' + row['id'], 'incident_id': row['id'], 'revision': row['revision'],
                       'observed_at': row['observed_at'], 'url': '/#incident?id=' + row['id']}
            ok, detail, gone = webpush.send(webpush.validate_subscription(subscription), vapid,
                vapid.get('subject') or 'https://localhost', payload,
                urgency='high' if severity == 'critical' else 'normal', ttl=900)
            if gone:
                expired = webpush.gone_endpoints(self.settings.state_path)
                expired.add(subscription['endpoint'])
                # This file is owned by the daemon, not the root subscription registry.
                atomic_write(self.settings.state_path / webpush.EXPIRED_FILE, sorted(expired))
            return NotificationResult('push', ok, 'expired' if gone else detail, skipped=gone)
        if channel == 'windows_toast':
            return notifier._send_windows_toast(title, body)
        if channel == 'discord':
            return notifier._send_discord(title, body, severity)
        return notifier._send_webhook(title, body, severity)

    def _channel_interval(self, channel: str, urgent: bool) -> int:
        if urgent:
            if channel == 'gmail':
                return max(self.settings.critical_reminder_seconds, self.settings.email_critical_reminder_seconds)
            return self.settings.critical_reminder_seconds
        return self.settings.reminder_cooldown_seconds

    def _deliver_one(self, destination, row, delivery, notifier, origin, ledger, now, send):
        delivery.update(status='sending', attempted_at=now, attempts=delivery['attempts'] + 1)
        ledger['updated_at'] = now
        self._save(ledger)  # Persist attempt before transport; restart cannot silently duplicate mail.
        try:
            result = (send or self.send)(destination, row, notifier, origin)
        except Exception as exc:
            result = NotificationResult(destination['channel'], False, type(exc).__name__)
        ambiguous = any(word in result.detail for word in ('Timeout', 'timed out', 'Disconnected'))
        status = ('accepted' if result.sent else 'skipped' if result.skipped else 'unknown' if ambiguous
                  else 'failed' if delivery['attempts'] >= 3 else 'retry')
        delivery.update(
            status=status,
            detail=('전송 서버에 접수됐습니다. 실제 수신 여부는 별도입니다.' if result.sent else
                    '구독 만료 또는 발송 조건 미충족' if result.skipped else
                    '접수 여부 미확인. 중복 발송을 피하기 위해 자동 재전송하지 않습니다.' if ambiguous else '전송에 실패했습니다.'),
            finished_at=self.clock(),
            next_at=now + (60, 300, 900)[min(2, delivery['attempts'] - 1)],
        )
        if status in ('retry', 'failed', 'unknown'):
            delivery['reason'] = failure_reason(result.detail)
        else:
            delivery.pop('reason', None)
        self._save(ledger)  # Durable before the journal line: a closed stdout must not lose it.
        if 'reason' in delivery:
            print(f"delivery channel={destination['channel']} status={status} "
                  f"attempt={delivery['attempts']} reason={delivery['reason']}", flush=True)
        return status

    def _add_to_gmail_buffer(self, policy: dict, row: dict, key: str, *, quiet_deferred: bool) -> None:
        buf = policy.setdefault('buffer', [])
        sig = (row['id'], row['revision'], row['state'])
        for existing in buf:
            if (existing.get('id'), existing.get('revision'), existing.get('state')) == sig:
                keys = existing.setdefault('dest_keys', [])
                if key not in keys:
                    keys.append(key)
                if quiet_deferred:
                    existing['quiet_deferred'] = True
                return
        if len(buf) >= _MAX_BUFFER_ITEMS:
            buf.pop(0)
        buf.append({
            'id': row['id'],
            'key': row.get('key', ''),
            'revision': row['revision'],
            'state': row['state'],
            'severity': row['severity'],
            'reason': row.get('reason', ''),
            'observed_at': row.get('observed_at', 0),
            'dest_keys': [key],
            'quiet_deferred': quiet_deferred,
        })

    def tick(self, *, send=None, max_sends=4):
        from .config import allowed_channels_for_severity
        from .daemon import in_quiet_hours
        now = self.clock()
        store = read_store(self.settings.state_path / 'incidents.json')
        if not store['updated_at'] or not 0 <= now - store['updated_at'] <= max(60, self.settings.interval_seconds * 3):
            return 0  # Stale state cannot generate a fresh alert or recovery claim.
        try:
            ledger = read_json(self.path, {'version': 1, 'events': {}})
        except (ValueError, UnicodeDecodeError):
            _quarantine_corrupt(self.path, now)
            ledger = {'version': 1, 'events': {}}
        if not isinstance(ledger, dict) or not isinstance(ledger.get('events'), dict):
            raise ValueError('Invalid delivery state')
        if ledger.get('version', 1) != 1:
            # A later version's ledger must not be rewritten in this format.
            raise ValueError('Unsupported delivery state version')
        records = ledger['events']
        saved_at = ledger.get('updated_at', 0)
        saved_content = self._content(ledger)
        if ledger.get('updated_at', 0) > now:
            for entry in records.values():
                entry['next_reminder_at'] = now + self.settings.reminder_cooldown_seconds
                for result in entry.get('destinations', {}).values():
                    result['next_at'] = min(result.get('next_at', now), now + 60)
                if isinstance(entry.get('channel_alerted_at'), dict):
                    for k, ts in list(entry['channel_alerted_at'].items()):
                        if type(ts) in (int, float) and ts > now:
                            entry['channel_alerted_at'][k] = now
        today = _local_day(now)
        policy = ledger.get('gmail_policy')
        if not isinstance(policy, dict):
            policy = {'day': today, 'sent_count': 0, 'last_alert_sent_at': 0.0, 'buffer': []}
            ledger['gmail_policy'] = policy
        if policy.get('day') != today:
            policy['day'] = today
            policy['sent_count'] = 0
        if not isinstance(policy.get('buffer'), list):
            policy['buffer'] = []
        if type(policy.get('last_alert_sent_at')) not in (int, float) or policy['last_alert_sent_at'] > now:
            policy['last_alert_sent_at'] = 0.0

        current_ids = {r['id'] for r in store['incidents']}
        records = {k: v for k, v in records.items() if k in current_ids}
        ledger['events'] = records
        notifier = Notifier(self.settings, self.shared)
        destinations = self.destinations(notifier)
        decisions = read_json_safe(self.shared / 'incident-decisions.json', {})
        if not isinstance(decisions, dict):
            decisions = {}
        snooze_raw = read_json_safe(self.shared / 'alert-snooze.json', {})
        legacy_snooze = snooze_raw.get('until', 0) if isinstance(snooze_raw, dict) else 0
        dash_raw = read_json_safe(self.shared / 'dashboard.json', {})
        origin = dash_raw.get('origin', '') if isinstance(dash_raw, dict) else ''
        in_quiet = in_quiet_hours(now, self.settings.alert_quiet_hours)
        quiet_mode = getattr(self.settings, 'email_quiet_mode', 'defer_except_emergency')
        burst_window = max(0, int(getattr(self.settings, 'email_burst_window_seconds', 300)))
        daily_limit = max(1, int(getattr(self.settings, 'email_daily_limit', 6)))
        email_recovery = bool(getattr(self.settings, 'email_recovery_notifications', False))

        count = 0
        next_wake = now + 3600.0
        # Collect ready Gmail sends across incidents so simultaneous bursts merge into one email.
        gmail_ready: list[tuple[dict, dict, str, dict, dict]] = []
        # Critical/new incidents take precedence over ordinary reminders.
        ordered = sorted(store['incidents'], key=lambda r: (r['severity'] == 'critical', r['opened_at']), reverse=True)
        for row in ordered:
            if row['state'] not in ('active', 'resolved'):
                continue
            if row['state'] == 'resolved' and not self.settings.recovery_notifications:
                continue
            if row['state'] == 'resolved' and (row.get('recovery_pending') or row.get('recovery_unconfirmed')):
                continue  # Only a recovery confirmed by observations is announced.
            decision = decisions.get(row['id'], {})
            deferred = (decision.get('choice') == 'defer' and decision.get('until', 0) > now
                        and decision.get('at', 0) <= now and decision.get('revision') == row['revision'])
            entry = records.get(row['id'])
            if row['state'] == 'resolved' and not entry:
                continue  # Do not announce a historical recovery to a newly registered recipient.
            changed = not entry or entry.get('revision') != row['revision']
            # A value that cannot be read now (unplugged drive, Windows not
            # answering) repeats the same old number, so even a critical one is
            # reminded only at the slower warning interval.
            urgent = row['severity'] == 'critical' and not row.get('stale')
            base_interval = self.settings.critical_reminder_seconds if urgent else self.settings.reminder_cooldown_seconds
            prev_notified = list(dict.fromkeys(
                (entry.get('notified_keys', []) if entry else [])
                + (list(entry.get('destinations', {})) if entry else [])
            ))
            prev_chan_at = dict(entry.get('channel_alerted_at', {})) if (entry and isinstance(entry.get('channel_alerted_at'), dict)) else {}
            if changed:
                recovery_keys = prev_notified if (entry and row['state'] == 'resolved') else []
                entry = {
                    'revision': row['revision'],
                    'next_reminder_at': now + base_interval,
                    'alerted_at': now,
                    'state': row['state'],
                    'destinations': {},
                    'recovery_keys': recovery_keys,
                    'notified_keys': prev_notified,
                    'channel_alerted_at': prev_chan_at,
                }
                records[row['id']] = entry
            else:
                entry.setdefault('notified_keys', prev_notified)
                entry.setdefault('channel_alerted_at', prev_chan_at)

            routed_channels = allowed_channels_for_severity(self.settings, row['severity'])
            for key, destination in destinations.items():
                channel = destination['channel']
                if row['state'] == 'resolved':
                    if key not in entry.get('recovery_keys', []):
                        continue
                    if channel == 'gmail' and not email_recovery:
                        continue
                elif routed_channels is not None and channel not in routed_channels:
                    continue

                if key not in entry['destinations'] and len(entry['destinations']) >= 48:
                    oldest = min(entry['destinations'], key=lambda k: entry['destinations'][k].get('attempted_at', 0))
                    entry['destinations'].pop(oldest)
                delivery = entry['destinations'].setdefault(key, {
                    'channel': channel, 'label': destination['label'],
                    'status': 'pending', 'attempts': 0, 'next_at': now,
                })
                if delivery['status'] == 'sending':
                    delivery.update(status='unknown', detail='이전 전송이 중단됐습니다. 접수 여부를 확인할 수 없습니다.')
                    delivery.pop('reason', None)  # It described an earlier attempt.

                # Per-destination reminder schedule (separates Gmail critical interval from Push/Toast).
                if not changed and row['state'] == 'active':
                    dest_interval = self._channel_interval(channel, urgent)
                    last_sent = entry['channel_alerted_at'].get(key, entry.get('alerted_at', 0))
                    if type(last_sent) not in (int, float) or last_sent <= 0 or last_sent > now:
                        last_sent = entry.get('alerted_at', now)
                    dest_due = last_sent + dest_interval
                    if dest_due > now:
                        next_wake = min(next_wake, dest_due)
                    non_gmail_quiet = channel != 'gmail' and row['severity'] == 'warning' and in_quiet
                    gmail_legacy_quiet = channel == 'gmail' and quiet_mode == 'off' and row['severity'] == 'warning' and in_quiet
                    if (now >= dest_due and not deferred and not non_gmail_quiet and not gmail_legacy_quiet
                            and legacy_snooze <= now
                            and delivery['status'] in ('accepted', 'suppressed', 'deferred', 'buffered')):
                        delivery.update(status='pending', attempts=0, next_at=now)
                        delivery.pop('reason', None)

                if delivery['status'] in ('pending', 'retry') and delivery['next_at'] > now:
                    next_wake = min(next_wake, float(delivery['next_at']))
                if (delivery['status'] not in ('pending', 'retry') or delivery['next_at'] > now
                        or (deferred and not changed)):
                    continue

                if channel == 'gmail':
                    gmail_ready.append((row, entry, key, destination, delivery))
                    continue

                if count >= max_sends:
                    next_wake = min(next_wake, now + 2.0)
                    continue
                if key not in entry['notified_keys']:
                    entry['notified_keys'].append(key)
                entry['channel_alerted_at'][key] = now
                entry['alerted_at'] = now
                entry['next_reminder_at'] = now + base_interval
                self._deliver_one(destination, row, delivery, notifier, origin, ledger, now, send)
                if delivery['status'] == 'retry':
                    next_wake = min(next_wake, float(delivery['next_at']))
                count += 1

        # Process Gmail guardrails: quiet-hours deferral, burst coalescing, and daily cap.
        count += self._process_gmail(
            gmail_ready, destinations, records, policy, notifier, origin, ledger, now, send,
            in_quiet=in_quiet, quiet_mode=quiet_mode, burst_window=burst_window,
            daily_limit=daily_limit, remaining_budget=max(0, max_sends - count),
        )
        if policy['buffer']:
            last_sent = float(policy.get('last_alert_sent_at') or 0.0)
            if in_quiet and quiet_mode != 'off':
                next_wake = min(next_wake, now + 60.0)
            elif burst_window > 0 and last_sent > 0 and now - last_sent < burst_window:
                next_wake = min(next_wake, last_sent + burst_window)
            else:
                next_wake = min(next_wake, now + 2.0)
        self._next_wake_at = next_wake

        # Persist only real changes, plus a periodic stamp for clock-rollback
        # detection; avoid pointless idle fsync churn.
        if self._content(ledger) != saved_content or not 0 <= now - saved_at < LEDGER_STAMP_SECONDS:
            ledger['updated_at'] = self.clock()
            self._save(ledger)
        return count

    def _process_gmail(
        self,
        gmail_ready: list[tuple[dict, dict, str, dict, dict]],
        destinations: dict,
        records: dict,
        policy: dict,
        notifier,
        origin: str,
        ledger: dict,
        now: float,
        send,
        *,
        in_quiet: bool,
        quiet_mode: str,
        burst_window: int,
        daily_limit: int,
        remaining_budget: int,
    ) -> int:
        sent_count = int(policy.get('sent_count') or 0)
        last_sent = float(policy.get('last_alert_sent_at') or 0.0)
        in_burst_cooldown = burst_window > 0 and last_sent > 0 and 0 <= now - last_sent < burst_window

        immediate_by_dest: dict[str, list[tuple[dict, dict, dict]]] = {}
        for row, entry, key, _dest, delivery in gmail_ready:
            if key not in entry['notified_keys']:
                entry['notified_keys'].append(key)
            if sent_count >= daily_limit:
                delivery.update(
                    status='suppressed',
                    detail=f'일일 이메일 발송 상한({daily_limit}통) 도달 · 푸시/토스트로 계속 알림',
                    finished_at=now,
                )
                entry['channel_alerted_at'][key] = now
                continue
            emergency = _is_emergency_breakthrough(row)
            quiet_defer = in_quiet and (
                quiet_mode == 'defer_all'
                or (quiet_mode == 'defer_except_emergency' and not emergency)
            )
            if quiet_defer:
                self._add_to_gmail_buffer(policy, row, key, quiet_deferred=True)
                delivery.update(
                    status='deferred',
                    detail='야간 억제 시간 중 보류 · 종료 후 요약 메일로 발송됩니다.',
                    finished_at=now,
                )
                entry['channel_alerted_at'][key] = now
                continue
            is_retry = delivery.get('status') == 'retry'
            if in_burst_cooldown and not emergency and not is_retry:
                self._add_to_gmail_buffer(policy, row, key, quiet_deferred=False)
                delivery.update(
                    status='buffered',
                    detail=f'버스트 묶음 대기 중({max(1, burst_window // 60)}분 창) · 통합 요약 메일로 발송됩니다.',
                    finished_at=now,
                )
                entry['channel_alerted_at'][key] = now
                continue
            immediate_by_dest.setdefault(key, []).append((row, entry, delivery))

        # Flush buffered items once quiet hours and burst cooldown have elapsed.
        flush_items: list[dict] = []
        flush_mode = 'burst'
        if policy['buffer']:
            remaining_buf = []
            for item in policy['buffer']:
                if item.get('quiet_deferred') and in_quiet and quiet_mode != 'off':
                    remaining_buf.append(item)
                elif not item.get('quiet_deferred') and (in_burst_cooldown or (in_quiet and quiet_mode != 'off')):
                    remaining_buf.append(item)
                else:
                    flush_items.append(item)
                    if item.get('quiet_deferred'):
                        flush_mode = 'morning'
            if flush_items:
                if sent_count >= daily_limit:
                    # Drop flushed items when already over daily cap; mark entries suppressed.
                    for item in flush_items:
                        ev = records.get(item.get('id'))
                        if ev:
                            for dk in item.get('dest_keys', []):
                                drow = ev.get('destinations', {}).get(dk)
                                if drow and drow.get('status') in ('deferred', 'buffered'):
                                    drow.update(
                                        status='suppressed',
                                        detail=f'일일 이메일 발송 상한({daily_limit}통) 도달 · 요약 생략',
                                        finished_at=now,
                                    )
                    policy['buffer'] = remaining_buf
                    flush_items = []
                else:
                    policy['buffer'] = remaining_buf

        if not immediate_by_dest and not flush_items:
            return 0
        if remaining_budget <= 0:
            # Put flushed items back if max_sends budget for this tick is already exhausted.
            if flush_items:
                policy['buffer'] = flush_items + policy['buffer']
            return 0

        # Build per-destination payloads (merging any immediate items + flushed buffer items).
        all_dest_keys = list(dict.fromkeys(
            list(immediate_by_dest.keys())
            + [dk for item in flush_items for dk in item.get('dest_keys', []) if dk in destinations]
        ))
        sent_this_tick = 0
        any_accepted = False
        cap_reached_after = (sent_count + 1) >= daily_limit

        for key in all_dest_keys:
            if sent_this_tick >= remaining_budget:
                break
            destination = destinations.get(key)
            if destination is None or destination['channel'] != 'gmail':
                continue
            imm = immediate_by_dest.get(key, [])
            buf_for_dest = [it for it in flush_items if key in it.get('dest_keys', [])]
            if not imm and not buf_for_dest:
                continue

            if len(imm) == 1 and not buf_for_dest:
                row, entry, delivery = imm[0]
                send_row = dict(row, _cap_reached=cap_reached_after, _daily_limit=daily_limit) if cap_reached_after else row
                entry['channel_alerted_at'][key] = now
                entry['alerted_at'] = now
                status = self._deliver_one(destination, send_row, delivery, notifier, origin, ledger, now, send)
                if status == 'accepted':
                    any_accepted = True
                sent_this_tick += 1
            else:
                digest_items = [
                    {
                        'id': r['id'], 'key': r.get('key', ''), 'revision': r['revision'],
                        'state': r['state'], 'severity': r['severity'],
                        'reason': r.get('reason', ''), 'observed_at': r.get('observed_at', 0),
                    }
                    for r, _, _ in imm
                ] + buf_for_dest
                # Deduplicate by (id, revision, state) preserving order.
                deduped: list[dict] = []
                seen_sigs: set[tuple] = set()
                for it in digest_items:
                    sig = (it.get('id'), it.get('revision'), it.get('state'))
                    if sig not in seen_sigs:
                        seen_sigs.add(sig)
                        deduped.append(it)
                has_crit = any(it.get('severity') == 'critical' and it.get('state') != 'resolved' for it in deduped)
                synthetic_row = {
                    'id': deduped[0]['id'],
                    'key': deduped[0].get('key', ''),
                    'state': 'active',
                    'severity': 'critical' if has_crit else 'warning',
                    'revision': deduped[0].get('revision', 1),
                    'observed_at': max(float(it.get('observed_at') or 0) for it in deduped),
                    'reason': deduped[0].get('reason', ''),
                    '_digest_items': deduped,
                    '_digest_mode': 'morning' if (buf_for_dest and flush_mode == 'morning') else 'burst',
                    '_cap_reached': cap_reached_after,
                    '_daily_limit': daily_limit,
                }
                # Pick primary delivery record for attempt persistence, then mirror outcome across bundled items.
                primary_delivery = imm[0][2] if imm else None
                if primary_delivery is None:
                    first_ev = records.get(deduped[0]['id'])
                    if first_ev and key in first_ev.get('destinations', {}):
                        primary_delivery = first_ev['destinations'][key]
                if primary_delivery is None:
                    primary_delivery = {'channel': 'gmail', 'label': destination['label'], 'status': 'pending', 'attempts': 0, 'next_at': now}
                for _, entry, _ in imm:
                    entry['channel_alerted_at'][key] = now
                    entry['alerted_at'] = now
                status = self._deliver_one(destination, synthetic_row, primary_delivery, notifier, origin, ledger, now, send)
                if status == 'accepted':
                    any_accepted = True
                # Mirror digest delivery outcome onto all other bundled entries.
                for _, _, drow in imm[1:]:
                    drow.update(
                        status=primary_delivery['status'],
                        detail=primary_delivery['detail'],
                        attempted_at=primary_delivery.get('attempted_at', now),
                        finished_at=primary_delivery.get('finished_at', now),
                        attempts=primary_delivery.get('attempts', 1),
                    )
                for it in buf_for_dest:
                    ev = records.get(it.get('id'))
                    if ev and key in ev.get('destinations', {}):
                        ev['destinations'][key].update(
                            status=primary_delivery['status'],
                            detail=primary_delivery['detail'],
                            attempted_at=primary_delivery.get('attempted_at', now),
                            finished_at=primary_delivery.get('finished_at', now),
                        )
                self._save(ledger)
                sent_this_tick += 1

        if any_accepted:
            policy['sent_count'] = sent_count + 1
            policy['last_alert_sent_at'] = now
            self._save(ledger)
        return sent_this_tick

    @staticmethod
    def _content(ledger):
        return json.dumps({k: v for k, v in ledger.items() if k != 'updated_at'}, sort_keys=True)

    def reports(self):
        """Independent schedule; a report never advances an incident's reminder clock."""
        from .daemon import email_heartbeat_due, email_heartbeat_slot, send_weekly_report
        now = self.clock()
        send_weekly_report(self.settings, now)
        path = self.settings.state_path / 'scheduled-delivery.json'
        record = read_json_safe(path, {}, now=now, quarantine=True)
        if not isinstance(record, dict):
            record = {}
        if not email_heartbeat_due(now, record.get('slot', ''), self.settings):
            return
        state = read_json_safe(self.settings.state_path / 'state.json', {})
        if not isinstance(state, dict):
            state = {}
        observed = state.get('updated_at', 0)
        if not observed or not 0 <= now - observed <= max(60, self.settings.interval_seconds * 3):
            return
        last_attempt, last_success = _scheduled_times(record)
        record.update(slot=email_heartbeat_slot(now, self.settings), attempted_at=now, status='unknown',
                      last_attempt_at=now, last_success_at=last_success, finished_at=0)
        atomic_write(path, record)
        dash = read_json_safe(self.shared / 'dashboard.json', {})
        origin = dash.get('origin', '') if isinstance(dash, dict) else ''
        text = ('WSL 정기 상태\n관측 시각: ' + datetime.fromtimestamp(observed).astimezone().isoformat(timespec='seconds')
                + '\n상태: ' + str(state.get('severity', 'unknown')) + '\n' + '\n'.join(state.get('reasons', []))
                + '\nTailscale 연결 후 경보별 원인과 영향을 확인하세요.\n' + str(origin) + '/#timeline?tab=incidents')
        try:
            results = Notifier(self.settings, self.shared).send('WSL 정기 상태', text, 'report', channels={'gmail'})
        except Exception as exc:
            results = [NotificationResult('gmail', False, type(exc).__name__)]
        result = next((r for r in results if r.channel == 'gmail'), None)
        ambiguous = result and any(word in result.detail for word in ('Timeout', 'timed out', 'Disconnected'))
        status = ('accepted' if result and result.sent else 'skipped' if not result or result.skipped else
                  'unknown' if ambiguous else 'failed')
        record.update(status=status, finished_at=self.clock())
        if status == 'accepted':
            record['last_success_at'] = record['finished_at']
        elif status == 'skipped':
            record.update(attempted_at=0, last_attempt_at=last_attempt)
        atomic_write(path, record)

    def _save(self, ledger):
        atomic_write(self.path, ledger)


class DeliveryWorker:
    """Event-driven notification worker (S4: avoids blind 2s JSON parsing & fsync churn)."""

    def __init__(self, settings, shared):
        self._settings_lock = threading.Lock()
        self.engine = Delivery(settings, shared)
        self.stop_event = threading.Event()
        self.wake_event = threading.Event()
        self._last_sig: tuple | None = None
        self._last_reports_at: float = 0.0
        self.thread = threading.Thread(target=self.run, name='wrg-notifications', daemon=True)

    def update_settings(self, settings) -> None:
        with self._settings_lock:
            changed = settings != self.engine.settings
            self.engine.settings = settings
        if changed:
            self._last_sig = None
            self.wake()

    def wake(self) -> None:
        self.wake_event.set()

    def start(self):
        self.thread.start()

    def _input_signature(self, settings) -> tuple:
        state_path = settings.state_path
        return (
            _stat_sig(state_path / 'incidents.json'),
            _stat_sig(self.engine.shared / 'incident-decisions.json'),
            _stat_sig(self.engine.shared / 'alert-snooze.json'),
            _stat_sig(self.engine.shared / 'push-subscriptions.json'),
        )

    def run(self):
        while not self.stop_event.is_set():
            self.wake_event.clear()
            try:
                with self._settings_lock:
                    current_settings = self.engine.settings
                self.engine.settings = current_settings
                now = self.engine.clock()
                sig = self._input_signature(current_settings)
                if sig != self._last_sig or now >= self.engine._next_wake_at:
                    self.engine.tick()
                    self._last_sig = self._input_signature(current_settings)
                if now - self._last_reports_at >= 30.0:
                    self.engine.reports()
                    self._last_reports_at = now
            except Exception as exc:
                print(f'notification worker unavailable: {type(exc).__name__}', flush=True)
            now = self.engine.clock()
            until_next = max(0.5, min(10.0, self.engine._next_wake_at - now)) if self.engine._next_wake_at > now else 2.0
            # Wait on wake_event so daemon writes or stop() resume immediately.
            self.wake_event.wait(until_next)

    def stop(self):
        self.stop_event.set()
        self.wake_event.set()
        self.thread.join(timeout=1)
