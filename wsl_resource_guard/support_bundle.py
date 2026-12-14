"""Privacy-safe diagnostic support bundle generator (CLI & Web).

Strictly excludes secrets.json, VAPID private keys, raw push endpoints,
raw process argv/cwd, Windows process names, and local VHDX paths.
"""
from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import platform
import sys
import time
from typing import Any

from . import __version__


def _sanitize_state(state: dict[str, Any]) -> dict[str, Any]:
    metrics = state.get('metrics') if isinstance(state.get('metrics'), dict) else {}
    safe_metrics = {
        k: v for k, v in metrics.items()
        if k not in ('host', 'disks')
    }
    raw_host = metrics.get('host') if isinstance(metrics.get('host'), dict) else {}
    if raw_host:
        safe_metrics['host'] = {
            k: v for k, v in raw_host.items()
            if k in ('schema', 'status', 'source', 'error', 'observed_at', 'attempted_at', 'failures',
                     'memory', 'vmmem', 'wslconfig', 'windows', 'gpu')
        }
    raw_disks = metrics.get('disks') if isinstance(metrics.get('disks'), list) else []
    safe_disks = []
    for disk in raw_disks:
        if not isinstance(disk, dict):
            continue
        item = {k: v for k, v in disk.items() if k not in ('mount', 'vhd')}
        if isinstance(disk.get('vhd'), dict):
            item['vhd'] = {k: v for k, v in disk['vhd'].items() if k != 'path'}
        safe_disks.append(item)
    safe_metrics['disks'] = safe_disks
    return {
        'version': state.get('version'),
        'updated_at': state.get('updated_at'),
        'severity': state.get('severity'),
        'reasons': list(state.get('reasons') or []),
        'observations': list(state.get('observations') or []),
        'pending_reasons': list(state.get('pending_reasons') or []),
        'last_channel_errors': dict(state.get('last_channel_errors') or {})
        if isinstance(state.get('last_channel_errors'), dict) else {},
        'session_count': len(state.get('sessions') or []),
        'mcp_count': state.get('mcp_count', 0),
        'mcp_process_count': state.get('mcp_process_count', 0),
        'mcp_rss_kib': state.get('mcp_rss_kib', 0),
        'metrics': safe_metrics,
    }


def _sanitize_incident(row: dict[str, Any]) -> dict[str, Any]:
    return {
        k: row.get(k)
        for k in ('id', 'key', 'state', 'severity', 'reason', 'opened_at', 'observed_at',
                  'resolved_at', 'revision', 'priority', 'stale', 'recovery_pending',
                  'recovery_unconfirmed', 'measurement', 'decision')
        if k in row
    }


def _sanitize_service(row: dict[str, Any]) -> dict[str, Any]:
    return {
        k: row.get(k)
        for k in ('id', 'kind', 'target', 'category', 'state', 'systemd_substate',
                  'autostart', 'autostart_label', 'memory_bytes', 'drift', 'error',
                  'restart_count', 'launcher_state', 'health', 'containers')
        if k in row
    }


def build_support_bundle(
    *,
    settings_info: dict[str, Any] | None = None,
    state: dict[str, Any] | None = None,
    incidents: list[dict[str, Any]] | None = None,
    services: list[dict[str, Any]] | None = None,
    audit: list[dict[str, Any]] | None = None,
    leaks: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Assemble a bounded, redacted JSON support bundle."""
    now = time.time()
    safe_settings: dict[str, Any] = {}
    if isinstance(settings_info, dict):
        safe_settings = {
            'load_warnings': list(settings_info.get('load_warnings') or []),
            'disk_drives': list(settings_info.get('disk_drives') or []),
            'disk_thresholds': dict(settings_info.get('disk_thresholds') or {}),
            'channels': dict(settings_info.get('channels') or {}),
            'channel_errors': dict(settings_info.get('channel_errors') or {}),
            'weekly_report': settings_info.get('weekly_report') or {},
            'code_copies': settings_info.get('code_copies') or {},
            'rules': {
                r['key']: r.get('value')
                for r in (settings_info.get('rules') or [])
                if isinstance(r, dict) and isinstance(r.get('key'), str)
            },
        }
    inc_rows = list(incidents or [])
    active_inc = [_sanitize_incident(r) for r in inc_rows if isinstance(r, dict) and r.get('state') != 'resolved'][:50]
    resolved_inc = [_sanitize_incident(r) for r in inc_rows if isinstance(r, dict) and r.get('state') == 'resolved'][:20]
    safe_audit = [
        {k: row.get(k) for k in ('time', 'op', 'id', 'action', 'ok', 'error') if k in row}
        for row in list(audit or [])[-30:]
        if isinstance(row, dict)
    ]
    return {
        'schema': 1,
        'redacted': True,
        'generated_at': now,
        'generated_iso': datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
        'version': __version__,
        'runtime': {
            'python': sys.version.split()[0],
            'platform': platform.platform(),
            'uid': os.getuid(),
        },
        'settings': safe_settings,
        'state': _sanitize_state(state or {}),
        'incidents': {'active': active_inc, 'recent_resolved': resolved_inc},
        'services': [_sanitize_service(s) for s in (services or []) if isinstance(s, dict)],
        'service_leaks': list(leaks or []),
        'recent_audit': safe_audit,
    }
