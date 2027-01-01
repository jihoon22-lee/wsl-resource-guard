from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field, fields, replace
import fcntl
from datetime import datetime, timedelta
import html
import json
import math
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import threading
import time

from . import atomic
from .safe_read import read_text
from .sdnotify import notify as notify_systemd
from .config import (CONFIG_RULES, WEB_EDITABLE_KINDS, ZERO_DISABLES_ALERT, Settings, check_relations,
                     coerce_config_value, write_config_value)
from .disks import disk_limits, disk_severity, read_disks
from .gpu import read_gpu
from .hostbridge import detected_vhd_path, read_host_snapshot
from .metrics import KIB_PER_GIB, SystemMetrics, read_system_metrics
from .notifications import SKIPPED_DETAILS, Notifier, NotificationResult
from .processes import ProcessSnapshot, SessionUsage, apply_cpu_rates, build_snapshot, process_start_ticks
from .trends import ProcessObserver
from .recent import RecentSamples
from .reporting import build_html_report, build_text_report, collect_resource_rows


# docs/data-formats.md describes state.json; additions keep this version.
STATE_VERSION = 1

# Written by the root service controller, readable by the owner's group.
SHARED_DIR = Path("/var/lib/wrg-shared")


def read_snooze_until(shared_dir: Path = SHARED_DIR, now: float | None = None) -> float:
    """Epoch until which alert reminders are paused from the dashboard, or 0."""
    try:
        data = json.loads((shared_dir / "alert-snooze.json").read_text(encoding="utf-8"))
        until = float(data.get("until") or 0)
    except (OSError, ValueError, TypeError, AttributeError, json.JSONDecodeError):
        return 0.0
    current = time.time() if now is None else now
    # A pause is capped at one day even if the file says otherwise.
    return until if current < until <= current + 86400 + 60 else 0.0


def read_service_leaks(shared_dir: Path = SHARED_DIR, now: float | None = None) -> list[dict]:
    """Fresh service memory leak detections written by the root controller."""
    try:
        data = json.loads(read_text(shared_dir / "service-leaks.json", max_bytes=65536))
    except (OSError, ValueError, json.JSONDecodeError):
        return []
    if not isinstance(data, dict):
        return []
    updated = data.get("updated_at")
    current = time.time() if now is None else now
    if type(updated) not in (int, float) or not (-60 <= current - float(updated) <= 900):
        return []
    raw_leaks = data.get("leaks")
    if not isinstance(raw_leaks, list):
        return []
    result: list[dict] = []
    for item in raw_leaks[:32]:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        if (type(item.get("from_bytes")) in (int, float)
                and type(item.get("to_bytes")) in (int, float)
                and type(item.get("hours")) in (int, float)):
            result.append({
                "id": item["id"][:80],
                "name": str(item.get("name") or item["id"])[:80],
                "from_bytes": float(item["from_bytes"]),
                "to_bytes": float(item["to_bytes"]),
                "hours": float(item["hours"]),
            })
    return result


@dataclass(slots=True)
class Evaluation:
    severity: str
    reasons: list[str]
    offenders: list[SessionUsage]
    observations: list[str] = field(default_factory=list)
    pending_reasons: list[str] = field(default_factory=list)
    condition_since: dict[str, float] = field(default_factory=dict, repr=False)
    psi_alert: dict = field(default_factory=dict, repr=False)
    conditions: list[dict] = field(default_factory=list, repr=False)
    critical_clear_since: dict[str, float] = field(default_factory=dict, repr=False)
    memory_diagnosis: dict | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class AlertCondition:
    key: str
    severity: str
    reason: str
    sustain_seconds: int = 0
    # When the value was observed, for sources sampled less often than the loop.
    # Sustain is then measured between observations: one reading that is merely
    # re-read on later samples never becomes "sustained".
    observed_at: float | None = None
    # False while the source cannot be read now and the value is the last one seen.
    current: bool = True


def oom_kill_victims(since: float) -> list[str]:
    """Names of processes the kernel OOM killer reaped since `since`."""
    try:
        completed = subprocess.run(
            [
                "journalctl", "-k", "-q", "--no-pager", "-o", "cat",
                "--since", f"@{max(0, int(since) - 5)}",
                "-g", "Killed process",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    victims: list[str] = []
    for line in completed.stdout.splitlines():
        match = re.search(r"Killed process \d+ \(([^)]+)\)", line)
        if match and match.group(1) not in victims:
            victims.append(match.group(1))
    return victims


HOST_UNOBSERVABLE_ALERT_SECONDS = 600


def diagnose_memory_correlation(metrics: SystemMetrics, settings: Settings) -> dict | None:
    """Cross-analyze Windows host RAM/Commit, vmmem, and WSL available RAM.

    Distinguishes benign WSL/Windows cache occupancy (Windows AvailableBytes low
    while Commit% is comfortable and WSL itself has ample free RAM) from real
    Windows memory starvation.
    """
    host = metrics.host if isinstance(metrics.host, dict) else {}
    if not host.get("schema") or host.get("status") != "ok":
        return None
    memory = host.get("memory")
    if not isinstance(memory, dict):
        return None
    number = lambda value: type(value) in (int, float) and value == value and 0 <= value < 2**63
    available, total = memory.get("available_bytes"), memory.get("total_bytes")
    if not number(available):
        return None
    host_avail_gib = available / 2**30
    host_total_gib = total / 2**30 if number(total) and total else None
    used, limit_bytes = memory.get("commit_used_bytes"), memory.get("commit_limit_bytes")
    commit_pct = (used / limit_bytes * 100.0) if (number(used) and number(limit_bytes) and limit_bytes > 0) else None
    wsl_avail_gib = metrics.mem_available_gib
    wsl_used_gib = max(0.0, metrics.mem_total_kib - metrics.mem_available_kib) / KIB_PER_GIB
    vmmem_gib = (metrics.vmmem_bytes / 2**30) if number(metrics.vmmem_bytes) else None
    vmmem_overhead_gib = (vmmem_gib - wsl_used_gib) if vmmem_gib is not None else None
    warn_limit = settings.warning_host_available_gib
    commit_gate = settings.host_ram_pressure_commit_percent
    if warn_limit <= 0 or host_avail_gib > warn_limit:
        return None
    if commit_pct is not None and commit_gate > 0 and commit_pct < commit_gate:
        reclaimable_hint = (
            vmmem_overhead_gib is not None and vmmem_overhead_gib >= 3.0
        ) or wsl_avail_gib >= 4.0
        if reclaimable_hint:
            vmmem_part = (
                f" (vmmem {vmmem_gib:.1f} GiB · WSL 실사용 {wsl_used_gib:.1f} GiB)"
                if vmmem_gib is not None
                else ""
            )
            return {
                "kind": "wsl_cache_starvation",
                "severity": "info",
                "title": "Windows 가용 RAM 낮음 · WSL/캐시 점유 추정 (실제 고갈 아님)",
                "detail": (
                    f"Windows 가용 RAM {host_avail_gib:.1f} GiB"
                    + (f" / {host_total_gib:.1f} GiB" if host_total_gib else "")
                    + f", 커밋 {commit_pct:.0f}% (게이트 {commit_gate:.0f}% 미만), "
                    + f"WSL 내부 여유 {wsl_avail_gib:.1f} GiB{vmmem_part}."
                ),
                "hint": ".wslconfig의 autoMemoryReclaim=gradual 설정 또는 memory 상한 조정을 검토하세요.",
                "host_available_gib": round(host_avail_gib, 2),
                "host_commit_percent": round(commit_pct, 1),
                "wsl_available_gib": round(wsl_avail_gib, 2),
                **({"vmmem_gib": round(vmmem_gib, 2)} if vmmem_gib is not None else {}),
            }
    return None


def _host_conditions(
    metrics: SystemMetrics,
    settings: Settings,
    observations: list[str],
    *,
    previous_critical: set[str] | None = None,
    host_unobservable_since: float = 0.0,
) -> list[AlertCondition]:
    """Windows running short of memory or commit, from the last host observation.

    Like the drives, a value that could not be refreshed keeps its alert and is
    marked as not current; a value that was never observed alerts nothing.
    N10: applies critical hysteresis when a critical condition is already active.
    N11: raises a low-priority warning when Windows becomes unobservable for >= 10 min.
    v0.5: gates host_ram behind Windows commit pressure unless available RAM falls
    below host_ram_critical_floor_gib, eliminating cache-only false positives.
    """
    host = metrics.host if isinstance(metrics.host, dict) else {}
    if not host.get("schema"):
        return []
    prev_crit = previous_critical or set()
    current = host.get("status") == "ok"
    conditions: list[AlertCondition] = []
    if not current:
        observations.append(f"Windows 호스트 조회 불가: {host.get('error') or '사유 미확인'}")
        # Alert only if Windows was previously observed or failed transiently (not on pure non-interop Linux).
        if (host.get("observed_at") is not None or host.get("status") in ("timeout", "busy", "error")):
            if 0 < host_unobservable_since <= metrics.timestamp and (
                metrics.timestamp - host_unobservable_since >= HOST_UNOBSERVABLE_ALERT_SECONDS
            ):
                mins = max(1, int((metrics.timestamp - host_unobservable_since) // 60))
                conditions.append(
                    AlertCondition(
                        "warning.host_unobservable",
                        "warning",
                        f"Windows 호스트 상태를 {mins}분 이상 관측하지 못했습니다 ({host.get('error') or '원인 미확인'})",
                        sustain_seconds=0,
                    )
                )
    memory = host.get("memory")
    number = lambda value: type(value) in (int, float) and value == value and 0 <= value < 2**63
    observed = host.get("observed_at")
    # A time from the future or an absurd one is not an observation.
    if not number(observed) or observed > metrics.timestamp + 60 or not isinstance(memory, dict):
        return conditions
    stale = "" if current else " (마지막 확인값 · 현재 조회 불가)"
    observed = float(observed)
    sustain = settings.host_alert_sustain_seconds
    used, limit_bytes = memory.get("commit_used_bytes"), memory.get("commit_limit_bytes")
    commit_pct = (used / limit_bytes * 100.0) if (number(used) and number(limit_bytes) and limit_bytes > 0) else None
    available, total = memory.get("available_bytes"), memory.get("total_bytes")
    if number(available):
        gib = available / 2**30
        whole = f" / {total / 2**30:.1f} GiB" if number(total) and total else ""
        commit_gate = settings.host_ram_pressure_commit_percent
        # Gate satisfied if gate is disabled (0), commit is unknown, or commit >= gate.
        gate_passed = (commit_gate <= 0 or commit_pct is None or commit_pct >= commit_gate)
        crit_margin = (min(0.5, max(0.1, (settings.warning_host_available_gib - settings.critical_host_available_gib) * 0.25))
                       if "critical.host_ram" in prev_crit and settings.warning_host_available_gib > settings.critical_host_available_gib > 0 else 0.0)
        crit_limit = settings.critical_host_available_gib + crit_margin if settings.critical_host_available_gib > 0 else 0.0
        warn_limit = settings.warning_host_available_gib
        # Extreme floor overrides the commit gate when physical RAM is nearly exhausted.
        floor = (
            min(settings.critical_host_available_gib, settings.host_ram_critical_floor_gib)
            if settings.critical_host_available_gib > 0 and settings.host_ram_critical_floor_gib > 0
            else 0.0
        )
        floor_limit = floor + (min(0.15, floor * 0.25) if "critical.host_ram" in prev_crit and floor > 0 else 0.0)
        commit_note = f", 커밋 {commit_pct:.0f}%" if commit_pct is not None else ""
        if commit_note and memory.get("commit_source") == "estimate":
            commit_note += " (추정)"
        reason = f"Windows 가용 RAM {gib:.1f} GiB{whole}{commit_note}{stale}"
        if gate_passed:
            for level, limit in (("critical", crit_limit), ("warning", warn_limit)):
                if limit > 0 and gib <= limit:
                    conditions.append(AlertCondition(f"{level}.host_ram", level, reason, sustain, observed, current))
        else:
            if floor_limit > 0 and gib <= floor_limit:
                conditions.append(AlertCondition("critical.host_ram", "critical", reason, sustain, observed, current))
            elif warn_limit > 0 and gib <= warn_limit:
                observations.append(
                    f"Windows 가용 RAM {gib:.1f} GiB{whole} · 커밋 {commit_pct:.0f}% (경보 게이트 {commit_gate:.0f}% 미만, 관찰 전용)"
                )
    if commit_pct is not None:
        reason = f"Windows 커밋 {commit_pct:.0f}% ({used / 2**30:.1f} / {limit_bytes / 2**30:.1f} GiB){stale}"
        if memory.get("commit_source") == "estimate":
            reason += " (추정)"
        crit_margin = (min(2.0, max(0.5, (settings.critical_host_commit_percent - settings.warning_host_commit_percent) * 0.25))
                       if "critical.host_commit" in prev_crit and settings.critical_host_commit_percent > settings.warning_host_commit_percent > 0 else 0.0)
        for level, limit in (("critical", settings.critical_host_commit_percent - crit_margin if settings.critical_host_commit_percent > 0 else 0.0),
                             ("warning", settings.warning_host_commit_percent)):
            if limit > 0 and commit_pct >= limit:
                conditions.append(AlertCondition(f"{level}.host_commit", level, reason, sustain, observed, current))
    return conditions


def evaluate(
    metrics: SystemMetrics,
    snapshot: ProcessSnapshot,
    settings: Settings,
    previous: SystemMetrics | None = None,
    condition_since: dict[str, float] | None = None,
    oom_victims: list[str] | None = None,
    *,
    previous_critical: set[str] | None = None,
    previous_sustained_critical: set[str] | None = None,
    critical_clear_since: dict[str, float] | None = None,
    host_unobservable_since: float = 0.0,
    service_leaks: list[dict] | None = None,
) -> Evaluation:
    conditions: list[AlertCondition] = []
    observations: list[str] = []
    prev_crit = previous_critical or set()
    prev_sustained_crit = previous_sustained_critical or set()
    prev_clear_since = critical_clear_since or {}
    memory_diagnosis = diagnose_memory_correlation(metrics, settings)

    for disk in metrics.disks:
        if disk.get("kind") != "windows":
            continue
        if disk.get("status") != "ok":
            observations.append(f"{disk['id']} 디스크 조회 불가: {disk.get('error', '')}")
        severity = disk_severity(disk, *disk_limits(settings, disk['id']))
        if severity in ("warning", "critical"):
            stale = " (마지막 확인값 · 현재 조회 불가)" if disk.get("status") != "ok" else ""
            conditions.append(AlertCondition(
                f"{severity}.disk.{disk['id']}", severity,
                f"{disk['id']} 디스크 여유 {disk['available_percent']:.1f}% "
                f"({disk['available_bytes'] / 2**30:.1f} GiB / {disk['total_bytes'] / 2**30:.1f} GiB){stale}",
            ))

    conditions.extend(
        _host_conditions(
            metrics,
            settings,
            observations,
            previous_critical=prev_crit,
            host_unobservable_since=host_unobservable_since,
        )
    )

    ram_crit_margin = (
        min(0.5, max(0.1, (settings.warning_available_gib - settings.critical_available_gib) * 0.25))
        if "critical.available_ram" in prev_crit and settings.warning_available_gib > settings.critical_available_gib
        else 0.0
    )
    if metrics.mem_available_gib <= settings.critical_available_gib + ram_crit_margin:
        conditions.append(
            AlertCondition(
                "critical.available_ram",
                "critical",
                f"가용 RAM {metrics.mem_available_gib:.1f} GiB",
            )
        )
    elif metrics.mem_available_gib <= settings.warning_available_gib:
        conditions.append(
            AlertCondition(
                "warning.available_ram",
                "warning",
                f"가용 RAM {metrics.mem_available_gib:.1f} GiB",
                settings.warning_available_sustain_seconds,
            )
        )

    if metrics.psi_some_avg60 is None or metrics.psi_full_avg60 is None:
        label = "미제공" if metrics.psi_status == "missing" else "수집 오류"
        observations.append(f"PSI 관측 불가 ({label}) · 자원 경보와 별도 수집 상태")
    elif metrics.psi_status == "legacy":
        observations.append("PSI 과거 수집 상태 미확인")
    critical_pressure = False
    psi_full_threshold = (
        settings.critical_psi_full_avg60 * 0.85
        if "critical.psi_full" in prev_crit
        else settings.critical_psi_full_avg60
    )
    if metrics.psi_full_avg60 is not None and metrics.psi_full_avg60 >= psi_full_threshold:
        critical_pressure = True
        conditions.append(
            AlertCondition(
                "critical.psi_full",
                "critical",
                f"메모리 완전 정체 PSI {metrics.psi_full_avg60:.2f}%",
                settings.critical_psi_sustain_seconds,
            )
        )
    elif (
        metrics.psi_full_avg60 is not None
        and metrics.psi_full_avg60 >= settings.critical_psi_full_low_ram_avg60
        and metrics.mem_available_gib <= settings.critical_psi_full_low_ram_available_gib
    ):
        critical_pressure = True
        conditions.append(
            AlertCondition(
                "critical.psi_full_low_ram",
                "critical",
                f"가용 RAM {metrics.mem_available_gib:.1f} GiB에서 "
                f"완전 정체 PSI {metrics.psi_full_avg60:.2f}%",
                settings.critical_psi_sustain_seconds,
            )
        )
    if not critical_pressure and metrics.psi_some_avg60 is not None and metrics.psi_some_avg60 >= settings.warning_psi_some_avg60:
        conditions.append(
            AlertCondition(
                "warning.psi_some",
                "warning",
                f"메모리 압력 PSI {metrics.psi_some_avg60:.2f}%",
                settings.warning_psi_sustain_seconds,
            )
        )

    if previous and metrics.oom_kills > previous.oom_kills:
        detail = f" (희생 프로세스: {', '.join(oom_victims[:3])})" if oom_victims else ""
        conditions.append(
            AlertCondition(
                "critical.oom_kill",
                "critical",
                f"OOM kill {metrics.oom_kills - previous.oom_kills}건 발생{detail}",
            )
        )
    if (
        metrics.swap_out_mib_per_minute >= settings.warning_swap_out_mib_per_minute
        and metrics.mem_available_gib <= settings.warning_swap_out_max_available_gib
    ):
        conditions.append(
            AlertCondition(
                "warning.swap_out",
                "warning",
                f"가용 RAM {metrics.mem_available_gib:.1f} GiB, "
                f"swap-out {metrics.swap_out_mib_per_minute:.0f} MiB/min",
                settings.warning_swap_out_sustain_seconds,
            )
        )

    session_observe_limit_kib = int(settings.session_observe_rss_gib * KIB_PER_GIB)
    session_limit_kib = int(settings.session_warning_rss_gib * KIB_PER_GIB)
    offenders = [session for session in snapshot.sessions if session.rss_kib >= session_observe_limit_kib]
    if offenders:
        top = offenders[0]
        observations.append(
            f"대형 세션 {top.provider} PID {top.root_pid}, "
            f"RSS {top.rss_kib / KIB_PER_GIB:.2f} GiB"
        )
    for session in snapshot.sessions:
        if session.rss_kib < session_limit_kib:
            continue
        conditions.append(
            AlertCondition(
                f"warning.session.{session.root_pid}",
                "warning",
                f"{session.provider} PID {session.root_pid} 트리 "
                f"{session.rss_kib / KIB_PER_GIB:.2f} GiB",
                settings.process_warning_sustain_seconds,
            )
        )

    if snapshot.mcp_rss_kib >= settings.mcp_observe_rss_gib * KIB_PER_GIB:
        observations.append(
            f"MCP 트리 {snapshot.mcp_count}개(프로세스 {snapshot.mcp_process_count}개), "
            f"RSS {snapshot.mcp_rss_kib / KIB_PER_GIB:.2f} GiB"
        )
    if snapshot.mcp_rss_kib >= settings.mcp_warning_rss_gib * KIB_PER_GIB:
        conditions.append(
            AlertCondition(
                "warning.mcp_total",
                "warning",
                f"MCP 트리 {snapshot.mcp_count}개(프로세스 {snapshot.mcp_process_count}개), "
                f"RSS {snapshot.mcp_rss_kib / KIB_PER_GIB:.2f} GiB",
                settings.process_warning_sustain_seconds,
            )
        )

    for leak in service_leaks or []:
        sid = str(leak.get("id") or "")
        if not sid:
            continue
        name = str(leak.get("name") or sid)
        from_gib = float(leak.get("from_bytes") or 0) / 2**30
        to_gib = float(leak.get("to_bytes") or 0) / 2**30
        hours = float(leak.get("hours") or 0)
        conditions.append(
            AlertCondition(
                f"warning.service_leak.{sid}",
                "warning",
                f"서비스 메모리 지속 증가 · {name} ({from_gib:.2f} → {to_gib:.2f} GiB / {hours:.1f}시간)",
                sustain_seconds=0,
            )
        )

    # Downgrade hysteresis: if a previously sustained critical condition rebounds
    # into its companion warning band, keep it critical for critical_downgrade_sustain_seconds
    # so 15-second boundary oscillations do not flap warning <-> critical.
    next_clear_since: dict[str, float] = {}
    if settings.critical_downgrade_sustain_seconds > 0 and prev_sustained_crit:
        active_keys = {c.key for c in conditions}
        warn_by_suffix = {
            c.key.split(".", 1)[1]: c
            for c in conditions
            if c.severity == "warning" and "." in c.key
        }
        for crit_key in sorted(prev_sustained_crit):
            if not crit_key.startswith("critical.") or crit_key in active_keys:
                continue
            suffix = crit_key.split(".", 1)[1]
            companion = warn_by_suffix.get(suffix)
            if companion is None:
                continue
            ref_ts = metrics.timestamp if companion.observed_at is None else min(companion.observed_at, metrics.timestamp)
            try:
                started_clear = float(prev_clear_since.get(crit_key, ref_ts))
            except (TypeError, ValueError):
                started_clear = ref_ts
            if started_clear > ref_ts or started_clear < 0:
                started_clear = ref_ts
            if ref_ts - started_clear < settings.critical_downgrade_sustain_seconds:
                next_clear_since[crit_key] = started_clear
                conditions.append(
                    AlertCondition(
                        crit_key,
                        "critical",
                        companion.reason,
                        sustain_seconds=0,
                        observed_at=companion.observed_at,
                        current=companion.current,
                    )
                )

    now = metrics.timestamp
    previous_since = condition_since or {}
    current_since: dict[str, float] = {}
    critical: list[str] = []
    warning: list[str] = []
    pending: list[str] = []
    psi_alert: dict = {}
    sustained: list[AlertCondition] = []
    for condition in conditions:
        reference = now if condition.observed_at is None else min(condition.observed_at, now)
        try:
            started_at = float(previous_since.get(condition.key, reference))
        except (TypeError, ValueError):
            started_at = reference
        if started_at > reference or started_at < 0:
            started_at = reference
        current_since[condition.key] = started_at
        elapsed = max(0.0, reference - started_at)
        if elapsed >= condition.sustain_seconds:
            sustained.append(condition)
            continue
        if not condition.current:
            # An old reading that cannot be refreshed makes no progress towards
            # an alert. Left "pending", it would hold every other recovery.
            del current_since[condition.key]
            continue
        remaining = max(1, math.ceil(condition.sustain_seconds - elapsed))
        wait = (f"{condition.severity}까지 {remaining}초" if condition.observed_at is None
                else f"다음 관측에서도 이어지면 {condition.severity}")
        pending.append(f"{condition.reason} ({wait})")
    # A host or held metric may report both levels so each keeps its own clock across a
    # crossing; only the higher sustained level is the alert.
    shadowed = {c.key.replace("critical.", "warning.", 1) for c in sustained
                if c.severity == "critical"}
    sustained = [c for c in sustained if c.key not in shadowed]
    for condition in sustained:
        (critical if condition.severity == "critical" else warning).append(condition.reason)
        if ".psi_" in condition.key:
            psi_alert = {"severity": condition.severity, "reasons": [condition.reason]}

    if critical:
        severity = "critical"
        reasons = critical + warning
    elif warning:
        severity = "warning"
        reasons = warning
    else:
        severity = "normal"
        reasons = []
    return Evaluation(
        severity,
        reasons,
        offenders,
        observations=observations,
        pending_reasons=pending,
        condition_since=current_since,
        psi_alert=psi_alert,
        conditions=[{'key': c.key, 'severity': c.severity, 'reason': c.reason} for c in sustained],
        critical_clear_since=next_clear_since,
        memory_diagnosis=memory_diagnosis,
    )


def stabilize_recovery(
    evaluation: Evaluation,
    old_severity: str,
    old_reasons: list[str],
    now: float,
    normal_since: float,
    settings: Settings,
) -> tuple[Evaluation, float, bool]:
    if evaluation.severity != "normal":
        return evaluation, 0.0, False
    if old_severity == "normal":
        return evaluation, 0.0, False
    if evaluation.pending_reasons:
        held = Evaluation(
            old_severity,
            old_reasons,
            evaluation.offenders,
            observations=evaluation.observations,
            pending_reasons=evaluation.pending_reasons,
            condition_since=evaluation.condition_since,
            memory_diagnosis=evaluation.memory_diagnosis,
        )
        return held, 0.0, False
    started_at = normal_since if 0 < normal_since <= now else now
    elapsed = max(0.0, now - started_at)
    if elapsed >= settings.recovery_sustain_seconds:
        return evaluation, started_at, True
    remaining = max(1, math.ceil(settings.recovery_sustain_seconds - elapsed))
    held = Evaluation(
        old_severity,
        old_reasons,
        evaluation.offenders,
        observations=evaluation.observations,
        pending_reasons=[f"정상 상태 확인 중 ({remaining}초 남음)"],
        condition_since=evaluation.condition_since,
        memory_diagnosis=evaluation.memory_diagnosis,
    )
    return held, started_at, False


def _state_float(state: dict[str, object], key: str) -> float:
    try:
        return float(state.get(key, 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _metrics_from_state(data: dict[str, object]) -> SystemMetrics | None:
    raw = data.get("metrics")
    if not isinstance(raw, dict):
        return None
    # Fields added by a newer version are ignored, so a rollback keeps the
    # previous sample instead of restarting every sustain and recovery clock.
    known = {item.name for item in fields(SystemMetrics)}
    try:
        metrics = SystemMetrics(**{key: value for key, value in raw.items() if key in known})
    except (TypeError, ValueError):
        return None
    numeric = ("timestamp", "mem_total_kib", "mem_available_kib", "swap_total_kib",
               "swap_free_kib",
               "pswpout_pages", "oom_kills", "swap_out_mib_per_minute",
               "pswpin_pages", "swap_in_mib_per_minute")
    if any(not isinstance(getattr(metrics, key), (int, float)) for key in numeric):
        return None
    for key in ("psi_some_avg60", "psi_full_avg60"):
        value = getattr(metrics, key)
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))
                                  or not math.isfinite(value) or not 0 <= value <= 100):
            return None
    if metrics.psi_status not in ("normal", "missing", "error", "legacy", "partial"):
        return None
    if not isinstance(metrics.host, dict) or metrics.host.get("schema") != 1:
        metrics.host = {}  # Unknown shape: collect again instead of trusting it.
    if not isinstance(metrics.pressure, dict):
        metrics.pressure = {}
    if not isinstance(metrics.gpu, dict):
        metrics.gpu = {}
    return metrics if isinstance(metrics.disks, list) else None


def load_state(path: Path) -> dict[str, object]:
    try:
        data = json.loads(read_text(path))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(path: Path, state: dict[str, object], *, durable: bool = False) -> None:
    """Atomic replace. The sample cache is rewritten every interval and is not
    flushed; records that must survive a crash pass durable=True."""
    atomic.write_json(path, state, compact=True, trailing_newline=True, durable=durable)


def _event_reports(
    metrics: SystemMetrics,
    snapshot: ProcessSnapshot,
    evaluation: Evaluation,
) -> tuple[str, str]:
    rows = collect_resource_rows(snapshot)
    arguments = (
        metrics,
        snapshot,
        evaluation.severity,
        evaluation.reasons,
        evaluation.observations,
        evaluation.pending_reasons,
        rows,
    )
    return build_text_report(*arguments), build_html_report(*arguments)


def _event_title(metrics: SystemMetrics, label: str = "WSL 자원") -> str:
    memory_used_gib = max(0, metrics.mem_total_kib - metrics.mem_available_kib) / KIB_PER_GIB
    memory_total_gib = metrics.mem_total_kib / KIB_PER_GIB
    swap_total_gib = metrics.swap_total_kib / KIB_PER_GIB
    disk_title = ""
    measured = [d for d in metrics.disks if d.get("kind") == "windows" and d.get("available_percent") is not None]
    if measured:
        lowest = min(measured, key=lambda d: d["available_percent"])
        disk_title = f" · Disk {lowest['id']} 여유 {lowest['available_percent']:.1f}%"
    return (
        f"{label} · RAM {memory_used_gib:.1f}/{memory_total_gib:.1f} GiB · "
        f"Swap {metrics.swap_used_gib:.1f}/{swap_total_gib:.1f} GiB{disk_title}"
    )


def _history_disks(disks: list) -> list:
    """Disk rows for history: the VHDX location reported by Windows is not kept."""
    rows = []
    for disk in disks:
        if isinstance(disk, dict) and isinstance(disk.get("vhd"), dict):
            disk = dict(disk, vhd={key: value for key, value in disk["vhd"].items() if key != "path"})
        rows.append(disk)
    return rows


def _history_metrics(metrics: SystemMetrics) -> dict:
    """Keep numeric Windows host & GPU summaries; exclude Windows process names and VHD paths."""
    from .storage import _extract_host_gpu
    raw = metrics.to_dict()
    host_mem, gpu_sum = _extract_host_gpu(raw)
    data = {key: value for key, value in raw.items() if key not in ("host", "gpu")}
    data["disks"] = _history_disks(data.get("disks") or [])
    if metrics.host:
        data['host_status'] = metrics.host.get('status')
    if host_mem:
        data["host_memory"] = host_mem
    if gpu_sum:
        data["gpu_summary"] = gpu_sum
    return data


def _history_record(metrics: SystemMetrics, snapshot: ProcessSnapshot, evaluation: Evaluation) -> dict[str, object]:
    from .storage import MCP_FIELDS
    from .timeline import condition_kind
    return {
        "timestamp": metrics.timestamp,
        "severity": evaluation.severity,
        "reasons": evaluation.reasons,
        "observations": evaluation.observations,
        "pending_reasons": evaluation.pending_reasons,
        "events": sorted({condition_kind(c['key']) for c in evaluation.conditions}),
        "mcp_groups": [
            {key: getattr(g, key) for key in MCP_FIELDS}
            for g in snapshot.mcp_groups[:64]
        ],
        "metrics": _history_metrics(metrics),
        "sessions": [session.to_dict() for session in snapshot.sessions],
        "mcp_rss_kib": snapshot.mcp_rss_kib,
        "mcp_count": snapshot.mcp_count,
        "mcp_process_count": snapshot.mcp_process_count,
    }


def append_history(state_dir: Path, record: dict[str, object], retention_days: int) -> None:
    from .storage import OwnerHistoryDB
    OwnerHistoryDB(state_dir).append_resource_sample(record, retention_days)


def should_log_sample(
    severity: str,
    last_severity: str | None,
    now: float,
    last_logged: float | None,
    interval: float = 600.0,
) -> bool:
    """Limit journal volume: log the first sample, severity changes, and a heartbeat."""
    if last_logged is None or last_severity is None or severity != last_severity:
        return True
    return now - last_logged >= interval


def _log_notification_results(results: list[NotificationResult]) -> None:
    for result in results:
        outcome = "sent" if result.sent else "skipped" if result.skipped else "not-sent"
        print(f"notification channel={result.channel} outcome={outcome} detail={result.detail}", flush=True)


def _record_channel_results(channel_errors: dict[str, str], results: list[NotificationResult]) -> None:
    for result in results:
        if result.sent or result.skipped:
            channel_errors.pop(result.channel, None)
        else:
            channel_errors[result.channel] = result.detail


def append_disk_history(state_dir: Path, metrics: SystemMetrics, retention_days: int) -> None:
    if not metrics.disks:
        return
    from .storage import OwnerHistoryDB
    OwnerHistoryDB(state_dir).append_disk_sample(metrics.timestamp, _history_disks(metrics.disks), retention_days)


def in_quiet_hours(now: float, spec: str) -> bool:
    """True when local time is inside an "HH[:MM]-HH[:MM]" window (may cross midnight)."""
    match = re.fullmatch(
        r"([01]?\d|2[0-3])(?::([0-5]\d))?-([01]?\d|2[0-3])(?::([0-5]\d))?",
        spec.strip(),
    )
    if not match:
        return False
    start = int(match.group(1)) * 60 + int(match.group(2) or 0)
    end = int(match.group(3)) * 60 + int(match.group(4) or 0)
    if start == end:
        return False
    local = datetime.fromtimestamp(now).astimezone()
    minutes = local.hour * 60 + local.minute
    if start < end:
        return start <= minutes < end
    return minutes >= start or minutes < end


def alert_reminder_due(
    severity: str,
    old_severity: str,
    now: float,
    last_alert: float,
    settings: Settings,
    snoozed: bool = False,
) -> bool:
    if severity == "normal":
        return False
    if severity != old_severity:
        return True
    # A dashboard snooze pauses reminders of an unchanged severity only.
    if snoozed:
        return False
    # Quiet hours suppress only warning reminders. Severity transitions above
    # already returned, and critical reminders and new disk conditions are kept.
    if severity == "warning" and in_quiet_hours(now, settings.alert_quiet_hours):
        return False
    interval = (
        settings.critical_reminder_seconds
        if severity == "critical"
        else settings.reminder_cooldown_seconds
    )
    return now - last_alert >= interval


def _duration_label(seconds: float) -> str:
    total_minutes = int(seconds // 60)
    days, remaining = divmod(total_minutes, 24 * 60)
    hours, minutes = divmod(remaining, 60)
    if days:
        return f"{days}일 {hours}시간"
    if hours:
        return f"{hours}시간 {minutes}분"
    if minutes:
        return f"{minutes}분"
    return f"{int(seconds)}초"


def email_hour_slot(now: float) -> str:
    return datetime.fromtimestamp(now).astimezone().strftime("%Y-%m-%dT%H")


def _heartbeat_at_or_before(now: float, settings: Settings) -> int:
    # Walk real minute boundaries instead of adding a civil hour: DST can
    # repeat/skip an hour, and some zones change offset by only 30 minutes.
    candidate = math.floor(now / 60) * 60
    minute = time.localtime(candidate).tm_min
    quick = candidate - ((minute - settings.email_heartbeat_minute) % 60) * 60
    if time.localtime(quick).tm_min == settings.email_heartbeat_minute:
        return quick
    for offset in range(181):
        stamp = candidate - offset * 60
        if time.localtime(stamp).tm_min == settings.email_heartbeat_minute:
            return stamp
    raise ValueError('Heartbeat schedule has no recent local minute')


def email_heartbeat_slot(now: float, settings: Settings) -> str:
    return f'epoch:{_heartbeat_at_or_before(now, settings)}'


def _last_email_slot_time(slot: str, settings: Settings) -> float | None:
    try:
        if slot.startswith('epoch:'):
            return float(int(slot[6:]))
        # Legacy civil-hour stamps lacked an offset/fold. Interpret them in
        # the current local zone once; all subsequent writes use epoch slots.
        return datetime.strptime(slot, '%Y-%m-%dT%H').replace(
            minute=settings.email_heartbeat_minute).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def email_heartbeat_due(now: float, last_email_hour_slot: str, settings: Settings) -> bool:
    if not settings.email_heartbeat_enabled:
        return False
    previous = _last_email_slot_time(last_email_hour_slot, settings)
    due = _heartbeat_at_or_before(now, settings)
    return previous is None or previous > now or previous < due


def next_email_heartbeat_at(
    now: float,
    last_email_hour_slot: str,
    settings: Settings,
) -> datetime | None:
    if not settings.email_heartbeat_enabled:
        return None
    if email_heartbeat_due(now, last_email_hour_slot, settings):
        return datetime.fromtimestamp(_heartbeat_at_or_before(now, settings)).astimezone()
    minute = math.floor(now / 60) * 60
    for offset in range(1, 181):
        candidate = minute + offset * 60
        if time.localtime(candidate).tm_min == settings.email_heartbeat_minute:
            return datetime.fromtimestamp(candidate).astimezone()
    raise ValueError('Heartbeat schedule has no upcoming local minute')


def _normalize_agent_gpu(host: object, timestamp: float) -> dict | None:
    """Convert fresh Windows Go agent GPU metrics into the unified metrics.gpu shape."""
    if (not isinstance(host, dict) or host.get("status") != "ok"
            or not isinstance(host.get("gpu"), dict)
            or host["gpu"].get("status") != "ok"
            or not isinstance(host["gpu"].get("devices"), list)):
        return None
    observed_gpu = host.get("observed_at") or timestamp
    norm_devices = []
    for dev in host["gpu"]["devices"][:16]:
        if not isinstance(dev, dict):
            continue
        used_mib = dev.get("memory_used_mib")
        total_mib = dev.get("memory_total_mib")
        norm_devices.append({
            "name": str(dev.get("name") or "")[:80],
            "memory_used_bytes": int(used_mib * 2**20) if isinstance(used_mib, (int, float)) else dev.get("memory_used_bytes"),
            "memory_total_bytes": int(total_mib * 2**20) if isinstance(total_mib, (int, float)) else dev.get("memory_total_bytes"),
            "utilization_percent": dev.get("util_percent", dev.get("utilization_percent")),
            **({"temperature_c": dev["temperature_c"]} if isinstance(dev.get("temperature_c"), (int, float)) else {}),
        })
    return {
        "status": "ok",
        "attempted_at": timestamp,
        "observed_at": float(observed_gpu),
        "devices": norm_devices,
        "source": "windows-agent",
    }


def _parse_condition_since(state: dict[str, object], sample_gap: bool) -> dict[str, float]:
    if sample_gap:
        return {}
    raw = state.get("condition_since", {})
    out: dict[str, float] = {}
    if isinstance(raw, dict):
        for key, value in raw.items():
            try:
                out[str(key)] = float(value)
            except (TypeError, ValueError):
                continue
    return out


def _apply_unobserved_holds(
    evaluation: Evaluation,
    metrics: SystemMetrics,
    settings: Settings,
    state: dict[str, object],
    recovery_from_severity: str,
    recovery_from_reasons: list[str],
    sample_gap: bool,
    now: float,
    normal_since: float,
) -> tuple[dict, float, float]:
    """Hold PSI, disk, and Windows host alerts when their latest observation is missing."""
    previous_psi_alert = state.get("psi_alert")
    if not isinstance(previous_psi_alert, dict):
        psi_reasons = [r for r in recovery_from_reasons if "PSI" in r]
        previous_psi_alert = ({"severity": recovery_from_severity, "reasons": psi_reasons}
                              if psi_reasons and recovery_from_severity != "normal" else {})
    psi_unobserved = metrics.psi_some_avg60 is None or metrics.psi_full_avg60 is None
    psi_alert = evaluation.psi_alert
    psi_pending = any(".psi_" in key for key in evaluation.condition_since) and not psi_alert
    psi_normal_since = 0.0
    hold_psi = False
    if not psi_alert and previous_psi_alert.get("severity") in ("warning", "critical"):
        if psi_unobserved or psi_pending:
            psi_alert = previous_psi_alert
            hold_psi = True
            normal_since = 0.0
        else:
            started = _state_float(state, "psi_normal_since")
            psi_normal_since = started if not sample_gap and 0 < started <= now else now
            if now - psi_normal_since < settings.recovery_sustain_seconds:
                psi_alert = previous_psi_alert
                hold_psi = evaluation.severity != "normal"
    if hold_psi:
        if psi_alert["severity"] == "critical" or evaluation.severity == "normal":
            evaluation.severity = psi_alert["severity"]
        evaluation.reasons.extend(r for r in psi_alert.get("reasons", []) if r not in evaluation.reasons)
        if psi_unobserved:
            evaluation.pending_reasons.append("PSI 관측 재개 후 정상 확인 필요")
        elif not psi_pending:
            remaining = max(1, math.ceil(settings.recovery_sustain_seconds - (now - psi_normal_since)))
            evaluation.pending_reasons.append(f"PSI 정상 상태 확인 중 ({remaining}초 남음)")

    disks_by_id = {disk["id"]: disk for disk in metrics.disks if disk.get("kind") == "windows"}
    configured_drives = {drive.rstrip(':').upper() + ':' for drive in settings.disk_drives}
    missing_disk_reasons = [
        reason for reason in recovery_from_reasons
        if any(reason.startswith(f'{drive} 디스크 ') and disks_by_id.get(drive, {}).get('status') != 'ok'
               for drive in configured_drives)
    ]
    if missing_disk_reasons and recovery_from_severity != 'normal':
        if recovery_from_severity == 'critical' or evaluation.severity == 'normal':
            evaluation.severity = recovery_from_severity
        evaluation.reasons.extend(r for r in missing_disk_reasons if r not in evaluation.reasons)
        evaluation.pending_reasons.append('디스크 관측 재개 후 정상 확인 필요')
        normal_since = 0.0

    from .incidents import _host_limits_off, _unobserved
    reason_severity = state.get("reason_severity") if isinstance(state.get("reason_severity"), dict) else {}
    missing_host_reasons = []
    for reason in recovery_from_reasons:
        key = ("host_ram:host" if reason.startswith("Windows 가용 RAM")
               else "host_commit:host" if reason.startswith("Windows 커밋") else "")
        level = reason_severity.get(reason, recovery_from_severity)
        if key and not _host_limits_off(key, settings, level) and _unobserved({"key": key}, metrics):
            missing_host_reasons.append(reason)
    if missing_host_reasons and recovery_from_severity != 'normal':
        held = "critical" if any(reason_severity.get(r, recovery_from_severity) == "critical"
                                 for r in missing_host_reasons) else "warning"
        if held == 'critical' or evaluation.severity == 'normal':
            evaluation.severity = held
        evaluation.reasons.extend(r for r in missing_host_reasons if r not in evaluation.reasons)
        evaluation.pending_reasons.append('Windows 관측 재개 후 정상 확인 필요')
        normal_since = 0.0
    return psi_alert, psi_normal_since, normal_since


def _persist_incidents(settings: Settings, evaluation: Evaluation, snapshot: ProcessSnapshot,
                       metrics: SystemMetrics, now: float) -> None:
    from .incidents import DamagedStore, atomic_write, read_store, reconcile, set_damage_aside
    incident_path = settings.state_path / 'incidents.json'
    try:
        try:
            previous_incidents = read_store(incident_path)
        except DamagedStore:
            aside = set_damage_aside(incident_path, now)
            print(f'incident store was unreadable; kept as {aside.name} and restarted', flush=True)
            previous_incidents = read_store(incident_path)
        damaged = previous_incidents.pop('damaged_rows', None)
        if damaged:
            aside = set_damage_aside(incident_path, now, rows=damaged)
            print(f'{len(damaged)} damaged incident row(s) kept in {aside.name}', flush=True)
        active_keys = {c['key'] for c in evaluation.conditions}
        pending = [{'key': key} for key in evaluation.condition_since if key not in active_keys]
        atomic_write(incident_path, reconcile(previous_incidents, evaluation.conditions, snapshot,
                                              metrics, settings, pending=pending))
    except (OSError, ValueError):
        print('incident storage unavailable; resource sample retained', flush=True)


def sample(settings: Settings, persist: bool = True,
           shared_dir: Path = SHARED_DIR, incident_mode: bool = False,
           observer: ProcessObserver | None = None) -> tuple[SystemMetrics, ProcessSnapshot, Evaluation]:
    state_path = settings.state_path / "state.json"
    state = load_state(state_path)
    newer = state.get("version", STATE_VERSION)
    if type(newer) is not int or newer > STATE_VERSION:
        state = {}
    previous = _metrics_from_state(state)
    metrics = read_system_metrics(previous)
    previous_host = previous.host if previous else {}
    metrics.disks = read_disks(
        settings.disk_drives, settings.wsl_vhd_path or detected_vhd_path(previous_host),
        previous.disks if previous else None, interval=settings.disk_refresh_seconds,
    )
    metrics.host = read_host_snapshot(previous_host, interval=settings.host_memory_refresh_seconds)
    agent_gpu = _normalize_agent_gpu(metrics.host, metrics.timestamp)
    metrics.gpu = agent_gpu if agent_gpu is not None else read_gpu(
        previous.gpu if previous else None, interval=settings.host_memory_refresh_seconds,
    )
    vmmem = metrics.host.get("vmmem") if isinstance(metrics.host.get("vmmem"), dict) else None
    observed, attempted = metrics.host.get("observed_at"), metrics.host.get("attempted_at")
    if (metrics.host.get("status") == "ok" and vmmem and type(observed) in (int, float)
            and type(vmmem.get("working_set_bytes")) is int):
        metrics.vmmem_bytes, metrics.vmmem_observed_at = vmmem["working_set_bytes"], float(observed)
    elif previous:
        # Keep the timestamp as provenance, never count a cached working set
        # as a new observation after a failure or when vmmem disappears.
        metrics.vmmem_observed_at = previous.vmmem_observed_at
    metrics.vmmem_attempted_at = float(attempted) if type(attempted) in (int, float) else 0.0

    snapshot = build_snapshot(settings.project_roots)
    clock_ticks = os.sysconf("SC_CLK_TCK")
    next_cpu = apply_cpu_rates(snapshot, state.get("cpu_jiffies", {}), metrics.timestamp, clock_ticks,
                               max_interval=2 * settings.interval_seconds)
    sample_gap = previous is None or (
        metrics.timestamp < previous.timestamp
        or metrics.timestamp - previous.timestamp > max(1, 2 * settings.interval_seconds)
    )
    condition_since = _parse_condition_since(state, sample_gap)
    now = metrics.timestamp
    host_unobservable_since = 0.0
    if isinstance(metrics.host, dict) and metrics.host.get("schema") and metrics.host.get("status") != "ok":
        prev_unobs = _state_float(state, "host_unobservable_since")
        host_unobservable_since = prev_unobs if 0 < prev_unobs <= now else now
    previous_critical = {key for key in condition_since if key.startswith("critical.")}
    raw_prev_sustained = state.get("sustained_critical", []) if not sample_gap else []
    previous_sustained_critical = (
        {str(k) for k in raw_prev_sustained if isinstance(k, str) and k.startswith("critical.")}
        if isinstance(raw_prev_sustained, list) else set()
    )
    raw_clear = state.get("critical_clear_since", {}) if not sample_gap else {}
    critical_clear_since = (
        {str(k): float(v) for k, v in raw_clear.items() if isinstance(v, (int, float))}
        if isinstance(raw_clear, dict) else {}
    )
    oom_victims = (
        oom_kill_victims(previous.timestamp)
        if previous and metrics.oom_kills > previous.oom_kills
        else []
    )
    service_leaks = read_service_leaks(shared_dir, now)
    evaluation = evaluate(
        metrics, snapshot, settings, previous, condition_since, oom_victims,
        previous_critical=previous_critical,
        previous_sustained_critical=previous_sustained_critical,
        critical_clear_since=critical_clear_since,
        host_unobservable_since=host_unobservable_since,
        service_leaks=service_leaks,
    )

    old_severity = str(state.get("severity", "normal"))
    old_notified_severity = str(state.get("notified_severity", old_severity))
    old_reasons = [str(r) for r in state.get("reasons", [])] if isinstance(state.get("reasons"), list) else []
    raw_notified = state.get("notified_reasons", old_reasons)
    notified_reasons = [str(r) for r in raw_notified] if isinstance(raw_notified, list) else old_reasons
    last_alert = _state_float(state, "last_alert")
    last_email_status = _state_float(state, "last_email_status")
    last_email_success = _state_float(state, "last_email_success")
    raw_channel_errors = state.get("last_channel_errors", {})
    channel_errors = (
        {str(k): str(v) for k, v in raw_channel_errors.items() if str(v) not in SKIPPED_DETAILS}
        if isinstance(raw_channel_errors, dict) else {}
    )
    last_email_hour_slot = str(state.get("last_email_hour_slot", "") or "")
    last_slot_time = _last_email_slot_time(last_email_hour_slot, settings)
    if last_slot_time is not None and last_slot_time > now:
        evaluation.observations.append('미래 heartbeat 처리 기록을 현재 스케줄로 재평가합니다.')
    normal_since = 0.0 if sample_gap else _state_float(state, "normal_since")
    abnormal_since = _state_float(state, "abnormal_since")
    recovery_from_severity = old_severity if old_severity != "normal" else old_notified_severity
    recovery_from_reasons = old_reasons if old_severity != "normal" else notified_reasons
    reason_severity = state.get("reason_severity") if isinstance(state.get("reason_severity"), dict) else {}

    psi_alert, psi_normal_since, normal_since = _apply_unobserved_holds(
        evaluation, metrics, settings, state,
        recovery_from_severity, recovery_from_reasons, sample_gap, now, normal_since,
    )
    evaluation, normal_since, _recovery_ready = stabilize_recovery(
        evaluation, recovery_from_severity, recovery_from_reasons, now, normal_since, settings,
    )
    if evaluation.severity == "normal":
        abnormal_since = 0.0
        old_notified_severity = "normal"
        notified_reasons = []
    elif not 0 < abnormal_since <= now:
        abnormal_since = min(evaluation.condition_since.values(), default=now)

    next_state: dict[str, object] = {
        "version": STATE_VERSION,
        "updated_at": now,
        "writer_pid": os.getpid(),
        "writer_start_ticks": process_start_ticks(os.getpid()),
        "severity": evaluation.severity,
        "notified_severity": old_notified_severity,
        "notified_reasons": notified_reasons,
        "reasons": evaluation.reasons,
        "reason_severity": {**{r: s for r, s in reason_severity.items() if r in evaluation.reasons},
                            **{c["reason"]: c["severity"] for c in evaluation.conditions}},
        "observations": evaluation.observations,
        "pending_reasons": evaluation.pending_reasons,
        "condition_since": evaluation.condition_since,
        "sustained_critical": sorted(
            c["key"] for c in evaluation.conditions if c.get("severity") == "critical"
        ),
        "critical_clear_since": evaluation.critical_clear_since,
        "memory_diagnosis": evaluation.memory_diagnosis,
        "normal_since": normal_since,
        "psi_alert": psi_alert,
        "psi_normal_since": psi_normal_since,
        "host_unobservable_since": host_unobservable_since,
        "abnormal_since": abnormal_since,
        "last_alert": last_alert,
        "last_email_status": last_email_status,
        "last_email_success": last_email_success,
        "last_email_hour_slot": last_email_hour_slot,
        "last_channel_errors": channel_errors,
        "metrics": metrics.to_dict(),
        "sessions": [session.to_dict() for session in snapshot.sessions],
        "mcp_rss_kib": snapshot.mcp_rss_kib,
        "mcp_count": snapshot.mcp_count,
        "mcp_process_count": snapshot.mcp_process_count,
        "cpu_jiffies": next_cpu,
    }
    if persist:
        if observer is not None:
            try:
                next_state['process_trends'] = observer.observe(snapshot, now, settings.interval_seconds)
            except Exception as exc:
                # Ancillary diagnostics must never prevent state, heartbeat or incident writes.
                print(f"process observation error={type(exc).__name__}", flush=True)
        save_state(state_path, next_state)
        try:
            from .hostbridge import write_wsl_heartbeat
            distro_name = metrics.host.get("distro", "") if isinstance(metrics.host, dict) else ""
            write_wsl_heartbeat(now, evaluation.severity, settings.interval_seconds, distro=str(distro_name or ""))
        except Exception as exc:
            print(f"heartbeat write error={type(exc).__name__}", flush=True)
        if incident_mode:
            _persist_incidents(settings, evaluation, snapshot, metrics, now)
    return metrics, snapshot, evaluation


# Disk trends read only the last record of each day, so hourly records are plenty.
DISK_HISTORY_INTERVAL_SECONDS = 3600


def record_history(
    settings: Settings,
    metrics: SystemMetrics,
    snapshot: ProcessSnapshot,
    evaluation: Evaluation,
    last_history: float,
    last_disk_history: float,
    recent: RecentSamples | None = None,
) -> tuple[float, float]:
    """Keep regular and incident sampling independent of notification delivery."""
    from .identity import boot_id
    due = metrics.timestamp - last_history >= settings.history_interval_seconds or metrics.timestamp < last_history
    if due or recent is not None:
        record = _history_record(metrics, snapshot, evaluation)
        record['boot_ref'] = boot_id() or None
    if due:
        record['cadence'] = math.ceil(settings.history_interval_seconds / settings.interval_seconds) * settings.interval_seconds
        append_history(settings.state_path, record, settings.retention_days)
        last_history = metrics.timestamp
    if recent is not None:
        try:
            recent.observe(settings, record, evaluation.conditions)
        except (OSError, ValueError, sqlite3.Error) as exc:
            print(f"recent history error={type(exc).__name__}", flush=True)
    if metrics.disks and metrics.timestamp - last_disk_history >= DISK_HISTORY_INTERVAL_SECONDS:
        append_disk_history(settings.state_path, metrics, settings.retention_days)
        last_disk_history = metrics.timestamp
    return last_history, last_disk_history


CONFIG_REQUEST_MAX_AGE_SECONDS = 600
# How often the idle wait between samples tells the service manager the loop is alive.
WATCHDOG_FEED_SECONDS = 5


def apply_config_request(settings: Settings, shared_dir: Path = SHARED_DIR,
                         now: float | None = None) -> dict | None:
    """Apply a dashboard config change (single key or batch) written by the service controller.

    The guard owns config.toml, so every change is validated and written here
    with the same rules as `wrg config set`. Each request id is handled once;
    the outcome is saved for the dashboard to show.
    """
    from .config import (
        _drive_row,
        is_web_editable,
        validate_batch_relations,
        validate_web_routing,
        write_config_batch,
    )
    try:
        request = json.loads((shared_dir / "config-request.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(request, dict) or not isinstance(request.get("id"), str):
        return None
    result_path = settings.state_path / "config-request-result.json"
    if load_state(result_path).get("id") == request["id"]:
        return None
    current = time.time() if now is None else now
    is_batch = isinstance(request.get("changes"), dict) or isinstance(request.get("disk_thresholds"), dict)
    key = request.get("key")
    result: dict[str, object] = {
        "id": request["id"],
        "key": key if not is_batch else "batch",
        "applied_at": current,
        "requested_at": request.get("requested_at"),
        "value": request.get("value") if not is_batch else None,
    }
    try:
        if current - float(request.get("requested_at") or 0) > CONFIG_REQUEST_MAX_AGE_SECONDS:
            raise ValueError("요청이 10분 넘게 처리되지 않아 만료됐습니다.")
        loaded = Settings.load(settings.config_path)
        if is_batch:
            raw_changes = request.get("changes") if isinstance(request.get("changes"), dict) else {}
            raw_disks = request.get("disk_thresholds")
            if raw_disks is not None and not isinstance(raw_disks, dict):
                raise ValueError("disk_thresholds는 드라이브별 표여야 합니다.")
            if not raw_changes and not raw_disks:
                raise ValueError("변경할 설정이 없습니다.")
            typed_changes: dict[str, object] = {}
            for ckey, cval in raw_changes.items():
                if not isinstance(ckey, str) or not is_web_editable(ckey):
                    raise ValueError(f"{ckey}: 웹에서 바꿀 수 없는 설정입니다.")
                typed = coerce_config_value(ckey, cval)
                if ckey in ZERO_DISABLES_ALERT and typed == 0:
                    raise ValueError(f"{ckey}: 경보를 끄는 값은 PC 터미널의 wrg config set으로만 설정할 수 있습니다.")
                if isinstance(typed, str):
                    validate_web_routing(loaded, ckey, typed)
                typed_changes[ckey] = typed
            typed_disks: dict[str, dict[str, float]] | None = None
            if raw_disks is not None:
                typed_disks = {}
                for drive, limits in raw_disks.items():
                    if not isinstance(drive, str) or len(drive) != 1 or not drive.isalpha():
                        raise ValueError("드라이브 문자가 올바르지 않습니다.")
                    letter = drive.upper()
                    if limits == {}:
                        typed_disks[letter] = {}
                    else:
                        row, problem = _drive_row(letter, limits)
                        if problem:
                            raise ValueError(f"disk_thresholds.{letter}: {problem}")
                        typed_disks[letter] = row
            validate_batch_relations(loaded, typed_changes, typed_disks)
            write_config_batch(settings.config_path, typed_changes, typed_disks)
            total = len(typed_changes) + (len(typed_disks) if typed_disks is not None else 0)
            result.update(ok=True, changes=typed_changes, disk_thresholds=typed_disks,
                          message=f"설정 {total}건을 적용했습니다.")
        else:
            if not isinstance(key, str) or not is_web_editable(key):
                raise ValueError("웹에서 바꿀 수 없는 설정입니다.")
            value = coerce_config_value(key, request.get("value"))
            if key in ZERO_DISABLES_ALERT and value == 0:
                raise ValueError("경보를 끄는 값은 PC 터미널의 wrg config set으로만 설정할 수 있습니다.")
            if isinstance(value, str):
                validate_web_routing(loaded, key, value)
            check_relations(loaded, key, value)
            write_config_value(settings.config_path, key, value)
            result.update(ok=True, value=value, message=f"{key} = {value!r} 적용")
    except (ValueError, TypeError, OSError) as exc:
        result.update(ok=False, message=str(exc))
    save_state(result_path, result, durable=True)
    print(f"config request id={request['id']} key={result['key']} ok={result['ok']}", flush=True)
    return result


def weekly_report_slot(now: float, last_slot: str, settings: Settings) -> str | None:
    """ISO week slot when the weekly report is due now and not yet sent."""
    if not settings.weekly_report_enabled:
        return None
    local = datetime.fromtimestamp(now).astimezone()
    # Due from the configured weekday and hour until the ISO week ends, so a PC
    # that was off at that time still sends this week's report once.
    if (local.weekday(), local.hour) < (settings.weekly_report_weekday, settings.weekly_report_hour):
        return None
    year, week, _ = local.isocalendar()
    slot = f"{year}-W{week:02d}"
    return slot if slot != last_slot else None


WEEKLY_RETRY_SECONDS = 3600
WEEKLY_MAX_ATTEMPTS = 3


def send_weekly_report(settings: Settings, now: float | None = None) -> bool:
    """Send this week's report once.

    The attempt is recorded before the transport, so an unwritable state
    directory cannot resend on every worker tick. A clear failure is retried
    hourly, at most three times; an interrupted send is not repeated.
    """
    from .reporting import build_weekly_report
    current = time.time() if now is None else now
    path = settings.state_path / "weekly-report.json"
    slot = weekly_report_slot(current, "", settings)
    if slot is None:
        return False
    record = load_state(path)
    attempts = 0
    if not record:
        # First run (or an unreadable record): there is no week of history to
        # report yet, and a catch-up must not fire the moment the guard starts.
        save_state(path, {"slot": slot, "sent_at": 0, "status": "skipped", "results": {}}, durable=True)
        return False
    if record.get("slot") == slot:
        attempts = record.get("attempts")
        retry_at = record.get("next_attempt_at")
        if (record.get("status") != "failed" or type(attempts) is not int
                or attempts >= WEEKLY_MAX_ATTEMPTS
                or type(retry_at) not in (int, float) or current < retry_at):
            return False
    entry: dict[str, object] = {"slot": slot, "sent_at": current, "status": "sending",
                               "attempts": attempts + 1, "next_attempt_at": current + WEEKLY_RETRY_SECONDS,
                               "results": {}}
    # Build the report before persisting status='sending' so a transient DB read error never burns the week's slot.
    title, text, html_message = build_weekly_report(settings.state_path, current)
    save_state(path, entry, durable=True)
    results = Notifier(settings).send(title, text, "report", channels={"gmail", "discord", "webhook"},
                                      html_message=html_message)
    _log_notification_results(results)
    delivered = any(result.sent for result in results)
    failed = any(not result.sent and not result.skipped for result in results)
    entry.update(status="failed" if failed and not delivered else "sent",
                 results={r.channel: r.detail for r in results})
    save_state(path, entry, durable=True)
    return True


def _config_mtime(path: Path) -> int | None:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


def _log_config_warnings(settings: Settings) -> None:
    for warning in settings.load_warnings:
        print(f"config warning {warning}", flush=True)


@contextmanager
def state_writer_lock(state_path: Path):
    """Lock the inode for the writer lifetime; stale PID text is informational."""
    state_path.mkdir(parents=True, exist_ok=True)
    fd = os.open(state_path / "daemon.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        import stat
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise RuntimeError("daemon lock must be a regular file")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(f"wsl-resource-guard already running for {state_path}") from exc
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        yield
    finally:
        os.close(fd)


def _reload_settings(active: Settings, proposed: Settings) -> Settings:
    if proposed.state_path.resolve() != active.state_path.resolve():
        print("config warning state_dir change requires reinstall/restart; keeping locked directory", flush=True)
        return replace(proposed, state_dir=active.state_dir)
    return proposed


def run_forever(settings: Settings) -> None:
    expected = os.environ.get('WRG_SYSTEM_STATE_DIR')
    if expected and settings.state_path.resolve() != Path(expected).resolve():
        print('config warning state_dir change requires reinstall; keeping installed directory', flush=True)
        settings = replace(settings, state_dir=expected)
    with state_writer_lock(settings.state_path):
        _run_locked(settings)


def _run_locked(settings: Settings) -> None:
    from .delivery import DeliveryWorker
    deliveries = DeliveryWorker(settings, SHARED_DIR)
    deliveries.start()
    stopping = False
    wake_event = threading.Event()

    def stop(_signum: int, _frame: object) -> None:
        nonlocal stopping
        stopping = True
        wake_event.set()

    def wake(_signum: int, _frame: object) -> None:
        wake_event.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGHUP, wake)
    last_history = last_disk_history = 0.0
    last_logged_at: float | None = None
    last_logged_severity: str | None = None
    config_mtime = _config_mtime(settings.config_path)
    print(f"wsl-resource-guard started interval={settings.interval_seconds}s", flush=True)
    _log_config_warnings(settings)
    notify_systemd('READY=1')
    last_feed = time.monotonic()
    observer = ProcessObserver()
    recent = RecentSamples()
    while not stopping:
        wake_event.clear()
        try:
            apply_config_request(settings)
        except Exception as exc:  # A bad request must never stop monitoring.
            print(f"config request error={type(exc).__name__}: {exc}", flush=True)
        latest_mtime = _config_mtime(settings.config_path)
        if latest_mtime != config_mtime:
            # Keep the old settings on a parse failure; the next edit retries.
            config_mtime = latest_mtime
            try:
                settings = _reload_settings(settings, Settings.load(settings.config_path))
                deliveries.update_settings(settings)
                print("config reloaded", flush=True)
                _log_config_warnings(settings)
            except Exception as exc:
                print(f"config reload error={type(exc).__name__}: {exc}", flush=True)
        started = time.monotonic()
        try:
            metrics, snapshot, evaluation = sample(settings, incident_mode=True, observer=observer)
            deliveries.update_settings(settings)
            deliveries.wake()
            last_history, last_disk_history = record_history(
                settings, metrics, snapshot, evaluation, last_history, last_disk_history, recent
            )
            if should_log_sample(
                evaluation.severity, last_logged_severity, time.time(), last_logged_at
            ):
                print(
                    f"sample severity={evaluation.severity} available_gib={metrics.mem_available_gib:.2f} "
                    f"swap_gib={metrics.swap_used_gib:.2f} sessions={len(snapshot.sessions)} "
                    f"mcp_trees={snapshot.mcp_count} mcp_processes={snapshot.mcp_process_count}",
                    flush=True,
                )
                last_logged_at = time.time()
                last_logged_severity = evaluation.severity
        except Exception as exc:  # The service must survive transient /proc races.
            print(f"sample error={type(exc).__name__}: {exc}", flush=True)
        # Fed only from this loop: a sample that never returns stops the signal
        # and the service manager restarts the guard after WatchdogSec.
        notify_systemd('WATCHDOG=1')
        last_feed = time.monotonic()
        remaining = max(0.0, settings.interval_seconds - (time.monotonic() - started))
        end = time.monotonic() + remaining
        while not stopping and time.monotonic() < end:
            if wake_event.wait(max(0.0, min(1.0, end - time.monotonic()))):
                break
            if time.monotonic() - last_feed >= WATCHDOG_FEED_SECONDS:
                notify_systemd('WATCHDOG=1')
                last_feed = time.monotonic()
    deliveries.stop()
    print("wsl-resource-guard stopped", flush=True)
