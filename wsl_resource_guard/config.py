from __future__ import annotations

import json
import os
import re
import tomllib

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import atomic
from .safe_read import read_text


def default_config_path() -> Path:
    override = os.environ.get("WRG_CONFIG")
    return Path(override).expanduser() if override else Path.home() / ".config/wsl-resource-guard/config.toml"


def default_secrets_path() -> Path:
    override = os.environ.get("WRG_SECRETS")
    return Path(override).expanduser() if override else Path.home() / ".config/wsl-resource-guard/secrets.json"


QUIET_HOURS_RE = re.compile(r"^([01]?\d|2[0-3])(:[0-5]\d)?-([01]?\d|2[0-3])(:[0-5]\d)?$")

# Canonical channel names accepted by alert_routing_warning / alert_routing_critical.
VALID_ROUTING_CHANNELS = frozenset({"push", "windows_toast", "gmail", "discord", "webhook"})
_ROUTING_ALIASES = {"toast": "windows_toast"}
VALID_EMAIL_QUIET_MODES = frozenset({"off", "defer_all", "defer_except_emergency"})


def parse_email_quiet_mode(raw: str) -> str:
    token = raw.strip().lower()
    if token not in VALID_EMAIL_QUIET_MODES:
        allowed = ", ".join(sorted(VALID_EMAIL_QUIET_MODES))
        raise ValueError(f"허용된 값({allowed}) 중 하나가 필요합니다.")
    return token


def parse_channel_routing(raw: str) -> str:
    """Normalize comma-separated channel names (empty string = all enabled channels)."""
    text = raw.strip()
    if not text:
        return ""
    seen: list[str] = []
    for part in text.split(","):
        token = part.strip().lower()
        if not token:
            continue
        token = _ROUTING_ALIASES.get(token, token)
        if token not in VALID_ROUTING_CHANNELS:
            allowed = ", ".join(sorted(VALID_ROUTING_CHANNELS))
            raise ValueError(f"허용된 채널({allowed})의 쉼표 구분 목록이 필요합니다.")
        if token not in seen:
            seen.append(token)
    return ",".join(seen)


def allowed_channels_for_severity(settings: "Settings", severity: str) -> set[str] | None:
    """Return allowed channel set for `severity`, or None when all enabled channels apply."""
    if severity == "critical":
        spec = settings.alert_routing_critical
    elif severity == "warning":
        spec = settings.alert_routing_warning
    else:
        return None
    normalized = spec.strip()
    if not normalized:
        return None
    return {
        _ROUTING_ALIASES.get(tok.strip().lower(), tok.strip().lower())
        for tok in normalized.split(",")
        if tok.strip()
    }

def validate_web_routing(settings: "Settings", key: str, value: str, changes: dict[str, Any] | None = None) -> None:
    """Web edits to alert_routing_* must keep at least one enabled channel active."""
    if key not in ("alert_routing_warning", "alert_routing_critical"):
        return
    if not value.strip():
        return  # Empty means all enabled channels.
    selected = {
        _ROUTING_ALIASES.get(tok.strip().lower(), tok.strip().lower())
        for tok in value.split(",")
        if tok.strip()
    }
    if not selected:
        return
    enabled_map = {
        "push": settings.push_enabled,
        "windows_toast": settings.windows_toast_enabled,
        "gmail": settings.gmail_enabled,
        "discord": settings.discord_enabled,
        "webhook": settings.webhook_enabled,
    }
    enabled = {ch for ch, on in enabled_map.items() if on}
    if enabled and not (selected & enabled):
        raise ValueError(f"{key}: 웹 설정에서는 현재 활성화된 알림 채널을 최소 1개 이상 포함해야 합니다.")


# key: (kind, minimum, maximum, 설명) — kind는 int/float/bool/quiet/channels/quiet_mode
CONFIG_RULES: dict[str, tuple[str, float, float, str]] = {
    "warning_available_gib": ("float", 0.1, 1024, "Warning: 가용 RAM 임계값 (GiB)"),
    "critical_available_gib": ("float", 0.1, 1024, "Critical: 가용 RAM 임계값 (GiB)"),
    "warning_psi_some_avg60": ("float", 0.1, 100, "Warning: PSI some 60초 평균 (%)"),
    "critical_psi_full_avg60": ("float", 0.1, 100, "Critical: PSI full 60초 평균 (%)"),
    "critical_psi_full_low_ram_avg60": ("float", 0.1, 100, "Critical: 낮은 RAM에서의 PSI full (%)"),
    "critical_psi_full_low_ram_available_gib": ("float", 0.1, 1024, "PSI 복합 판정의 낮은 RAM 기준 (GiB)"),
    "warning_swap_out_mib_per_minute": ("float", 1, 102400, "Warning: swap-out 속도 (MiB/분)"),
    "warning_swap_out_max_available_gib": ("float", 0.1, 1024, "swap-out 경보의 가용 RAM 상한 (GiB)"),
    "warning_disk_free_percent": ("float", 1, 95, "Warning: 디스크 여유 (%)"),
    "critical_disk_free_percent": ("float", 0.5, 95, "Critical: 디스크 여유 (%)"),
    "warning_disk_free_gib": ("float", 0, 100000, "Warning 예외: 여유가 이 용량(GiB) 이상이면 경보 안 함 (0=사용 안 함)"),
    "critical_disk_free_gib": ("float", 0, 100000, "Critical 예외: 여유가 이 용량(GiB) 이상이면 경보 안 함 (0=사용 안 함)"),
    "warning_host_available_gib": ("float", 0, 1024, "Warning: Windows 가용 RAM (GiB, 0=사용 안 함)"),
    "critical_host_available_gib": ("float", 0, 1024, "Critical: Windows 가용 RAM (GiB, 0=사용 안 함)"),
    "host_ram_pressure_commit_percent": ("float", 0, 100, "Windows 가용 RAM 경보의 최소 커밋 게이트 (%, 0=게이트 끔)"),
    "host_ram_critical_floor_gib": ("float", 0.1, 1024, "커밋 게이트와 무관하게 Critical로 판정할 Windows 가용 RAM 극단 하한 (GiB)"),
    "warning_host_commit_percent": ("float", 0, 100, "Warning: Windows 커밋 사용률 (%, 0=사용 안 함)"),
    "critical_host_commit_percent": ("float", 0, 100, "Critical: Windows 커밋 사용률 (%, 0=사용 안 함)"),
    "host_alert_sustain_seconds": ("int", 30, 3600, "Windows 호스트 경보 지속 시간 (초)"),
    "session_observe_rss_gib": ("float", 0.5, 1024, "세션 관찰 시작 RSS (GiB)"),
    "session_warning_rss_gib": ("float", 0.5, 1024, "Warning: 세션 RSS (GiB)"),
    "mcp_observe_rss_gib": ("float", 0.5, 1024, "MCP 관찰 시작 RSS (GiB)"),
    "mcp_warning_rss_gib": ("float", 0.5, 1024, "Warning: MCP RSS (GiB)"),
    "stale_session_hours": ("float", 1, 720, "오래된 세션 표시 기준 (시간)"),
    "interval_seconds": ("int", 5, 600, "샘플링 주기 (초)"),
    "history_interval_seconds": ("int", 10, 86400, "이력 기록 주기 (초)"),
    "incident_samples_enabled": ("bool", 0, 0, "사건 전후 2분 고해상도 이력 보존"),
    "retention_days": ("int", 1, 365, "이력 보존 일수"),
    "reminder_cooldown_seconds": ("int", 60, 604800, "Warning 재알림 간격 (초)"),
    "critical_reminder_seconds": ("int", 60, 86400, "Critical 재알림 간격 · 푸시/토스트 (초)"),
    "critical_downgrade_sustain_seconds": ("int", 0, 3600, "Critical 해제 후 Warning 하향 전 유지 시간 (초)"),
    "escalation_cooldown_seconds": ("int", 60, 86400, "동일 사건 Critical 재상승 시 재알림 억제 쿨다운 (초)"),
    "recovery_sustain_seconds": ("int", 10, 3600, "회복 판정 유지 시간 (초)"),
    "recovery_notifications": ("bool", 0, 0, "회복 알림 사용 (푸시·토스트 등)"),
    "disk_refresh_seconds": ("int", 15, 3600, "디스크 측정 주기 (초)"),
    "process_warning_sustain_seconds": ("int", 10, 3600, "세션/MCP 경보 지속 시간 (초)"),
    "warning_available_sustain_seconds": ("int", 5, 600, "가용 RAM 경보 지속 시간 (초)"),
    "warning_psi_sustain_seconds": ("int", 5, 600, "PSI 경보 지속 시간 (초)"),
    "critical_psi_sustain_seconds": ("int", 5, 600, "Critical PSI 지속 시간 (초)"),
    "warning_swap_out_sustain_seconds": ("int", 5, 600, "swap-out 경보 지속 시간 (초)"),
    "alert_quiet_hours": ("quiet", 0, 0, "야간 억제 시간대 HH[:MM]-HH[:MM] (빈 값=해제)"),
    "email_quiet_mode": ("quiet_mode", 0, 0, "야간 Gmail 정책 (defer_except_emergency/defer_all/off)"),
    "email_daily_limit": ("int", 1, 100, "Gmail 일일 최대 경보 메일 수 (초과 시 당일 억제)"),
    "email_burst_window_seconds": ("int", 0, 3600, "Gmail 동시·연쇄 경보 묶음 대기 창 (초, 0=즉시)"),
    "email_critical_reminder_seconds": ("int", 300, 604800, "Gmail Critical 재알림 간격 (초)"),
    "email_recovery_notifications": ("bool", 0, 0, "Gmail 회복 확인 메일 발송 (끄면 푸시·토스트만 회복 알림)"),
    "alert_routing_warning": ("channels", 0, 0, "Warning 경보 채널 필터 (예: push,windows_toast · 빈 값=전체)"),
    "alert_routing_critical": ("channels", 0, 0, "Critical 경보 채널 필터 (예: push,gmail,windows_toast · 빈 값=전체)"),
    "email_heartbeat_enabled": ("bool", 0, 0, "정기 이메일 heartbeat 사용"),
    "email_heartbeat_minute": ("int", 0, 59, "heartbeat 발송 분"),
    "windows_toast_enabled": ("bool", 0, 0, "Windows 토스트 알림 사용"),
    "gmail_enabled": ("bool", 0, 0, "Gmail 알림 사용"),
    "discord_enabled": ("bool", 0, 0, "Discord 알림 사용"),
    "webhook_enabled": ("bool", 0, 0, "범용 webhook 알림 사용 (URL은 secrets.json의 webhook_url)"),
    "host_memory_refresh_seconds": ("int", 60, 3600, "Windows 호스트 상태 수집 주기 (초)"),
    "push_enabled": ("bool", 0, 0, "등록한 기기로 브라우저 푸시 알림"),
    "weekly_report_enabled": ("bool", 0, 0, "주간 리포트 발송 (Gmail·Discord·webhook)"),
    "weekly_report_weekday": ("int", 0, 6, "주간 리포트 요일 (0=월 … 6=일)"),
    "weekly_report_hour": ("int", 0, 23, "주간 리포트 발송 시각 (시)"),
}

# For these, 0 switches an alert level off. Like the channel switches, that
# stays terminal-only so a web session cannot silence alerting.
ZERO_DISABLES_ALERT = frozenset({
    "warning_host_available_gib", "critical_host_available_gib",
    "warning_host_commit_percent", "critical_host_commit_percent",
})

# Keys the dashboard may change (through the guard daemon): numeric
# thresholds and intervals with fixed ranges, plus non-silencing schedule/quiet
# and channel-routing controls (routing validated to keep >=1 enabled channel).
# Channel switches and 0-disables-alert values stay terminal-only.
WEB_EDITABLE_KINDS = ("int", "float")
WEB_EXTRA_EDITABLE_KEYS = frozenset({
    "alert_quiet_hours",
    "email_quiet_mode",
    "email_recovery_notifications",
    "alert_routing_warning",
    "alert_routing_critical",
    "weekly_report_enabled",
})


def is_web_editable(key: str) -> bool:
    return key in CONFIG_RULES and (
        CONFIG_RULES[key][0] in WEB_EDITABLE_KINDS or key in WEB_EXTRA_EDITABLE_KEYS
    )

# Settings view grouping: ordered (panel title, keys). Every CONFIG_RULES key
# must appear exactly once — test_config.py asserts the coverage.
CONFIG_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("메모리·PSI 경보", (
        "warning_available_gib",
        "critical_available_gib",
        "warning_psi_some_avg60",
        "critical_psi_full_avg60",
        "critical_psi_full_low_ram_avg60",
        "critical_psi_full_low_ram_available_gib",
        "warning_swap_out_mib_per_minute",
        "warning_swap_out_max_available_gib",
        "warning_available_sustain_seconds",
        "warning_psi_sustain_seconds",
        "critical_psi_sustain_seconds",
        "warning_swap_out_sustain_seconds",
    )),
    ("디스크", (
        "warning_disk_free_percent",
        "critical_disk_free_percent",
        "warning_disk_free_gib",
        "critical_disk_free_gib",
    )),
    ("Windows 호스트", (
        "warning_host_available_gib",
        "critical_host_available_gib",
        "host_ram_pressure_commit_percent",
        "host_ram_critical_floor_gib",
        "warning_host_commit_percent",
        "critical_host_commit_percent",
        "host_alert_sustain_seconds",
    )),
    ("세션·MCP", (
        "session_observe_rss_gib",
        "session_warning_rss_gib",
        "mcp_observe_rss_gib",
        "mcp_warning_rss_gib",
        "stale_session_hours",
        "process_warning_sustain_seconds",
    )),
    ("알림", (
        "reminder_cooldown_seconds",
        "critical_reminder_seconds",
        "critical_downgrade_sustain_seconds",
        "escalation_cooldown_seconds",
        "recovery_sustain_seconds",
        "recovery_notifications",
        "alert_quiet_hours",
        "email_quiet_mode",
        "email_daily_limit",
        "email_burst_window_seconds",
        "email_critical_reminder_seconds",
        "email_recovery_notifications",
        "alert_routing_warning",
        "alert_routing_critical",
        "email_heartbeat_enabled",
        "email_heartbeat_minute",
        "windows_toast_enabled",
        "gmail_enabled",
        "discord_enabled",
        "webhook_enabled",
        "push_enabled",
        "weekly_report_enabled",
        "weekly_report_weekday",
        "weekly_report_hour",
    )),
    ("수집·보존", (
        "interval_seconds",
        "history_interval_seconds",
        "incident_samples_enabled",
        "retention_days",
        "disk_refresh_seconds",
        "host_memory_refresh_seconds",
    )),
)

# 변경 후에도 왼쪽 값이 오른쪽보다 커야 하는 관계
CONFIG_RELATIONS = (
    ("warning_available_gib", "critical_available_gib"),
    ("warning_disk_free_percent", "critical_disk_free_percent"),
    ("session_warning_rss_gib", "session_observe_rss_gib"),
    ("mcp_warning_rss_gib", "mcp_observe_rss_gib"),
)

# Ordered only when both are set; 0 turns that floor off.
CONFIG_OPTIONAL_RELATIONS = (
    ("warning_disk_free_gib", "critical_disk_free_gib"),
    ("warning_host_available_gib", "critical_host_available_gib"),
    # Commit usage rises towards the limit, so critical is the larger value.
    ("critical_host_commit_percent", "warning_host_commit_percent"),
)

# [disk_thresholds.<letter>] keys and their ranges; unset keys use the global value.
DISK_LIMIT_KEYS = {
    "warning_free_percent": (1, 95),
    "critical_free_percent": (0.5, 95),
    "warning_free_gib": (0, 100000),
    "critical_free_gib": (0, 100000),
}

# Keys that `wrg config set` does not edit but a hand-written file may contain.
STRUCTURED_KEYS = {
    "disk_thresholds": "drive_table",
    "project_roots": "path_list",
    "disk_drives": "drive_list",
    "wsl_vhd_path": "text",
    "toast_app_id": "text",
    "state_dir": "path",
    "email_heartbeat_interval_seconds": "legacy_int",
}


def parse_config_value(key: str, raw: str):
    """Parse a `wrg config set` argument (always a string) for a CONFIG_RULES key."""
    kind, low, high, _ = CONFIG_RULES[key]
    if kind == "bool":
        if raw.lower() in ("true", "on", "1", "yes"):
            return True
        if raw.lower() in ("false", "off", "0", "no"):
            return False
        raise ValueError("true/false 값이 필요합니다.")
    if kind == "quiet":
        if raw and not QUIET_HOURS_RE.fullmatch(raw):
            raise ValueError("HH[:MM]-HH[:MM] 형식이 필요합니다. 예: 23-08, 23:30-07:15")
        return raw
    if kind == "channels":
        return parse_channel_routing(raw)
    if kind == "quiet_mode":
        return parse_email_quiet_mode(raw)
    try:
        value = int(raw) if kind == "int" else float(raw)
    except ValueError:
        raise ValueError("숫자 값이 필요합니다.") from None
    if not low <= value <= high:
        raise ValueError(f"{low:g}~{high:g} 범위가 필요합니다.")
    return value


def coerce_config_value(key: str, value: Any):
    """Validate a value already typed by TOML; raise ValueError with a short reason."""
    if key in CONFIG_RULES:
        kind, low, high, _ = CONFIG_RULES[key]
        if kind == "bool":
            if isinstance(value, bool):
                return value
            raise ValueError("true/false 값이 필요합니다.")
        if kind == "quiet":
            if isinstance(value, str) and (not value or QUIET_HOURS_RE.fullmatch(value)):
                return value
            raise ValueError("HH[:MM]-HH[:MM] 형식의 문자열이 필요합니다.")
        if kind == "channels":
            if isinstance(value, str):
                return parse_channel_routing(value)
            raise ValueError("쉼표 구분 채널 문자열이 필요합니다.")
        if kind == "quiet_mode":
            if isinstance(value, str):
                return parse_email_quiet_mode(value)
            raise ValueError("문자열 값이 필요합니다.")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("숫자 값이 필요합니다.")
        # Check bounds before conversion: TOML integers may overflow a float.
        if not low <= value <= high:
            raise ValueError(f"{low:g}~{high:g} 범위가 필요합니다.")
        if kind == "int":
            if isinstance(value, float) and not value.is_integer():
                raise ValueError("정수 값이 필요합니다.")
            return int(value)
        return float(value)
    kind = STRUCTURED_KEYS[key]
    if kind == "path_list":
        if isinstance(value, list) and value and all(isinstance(item, str) and item for item in value):
            return value
        raise ValueError("비어 있지 않은 경로 문자열 목록이 필요합니다.")
    if kind == "drive_list":
        if isinstance(value, list) and all(
            isinstance(item, str) and re.fullmatch("[A-Za-z]", item) for item in value
        ):
            return [item.upper() for item in value]
        raise ValueError('드라이브 문자 목록이 필요합니다. 예: ["C", "D"]')
    if kind == "drive_table":
        if not isinstance(value, dict):
            raise ValueError("드라이브별 표가 필요합니다. 예: [disk_thresholds.E]")
        table = {}
        for drive, limits in value.items():
            row, problem = _drive_row(drive, limits)
            if problem:
                raise ValueError(problem)
            table[str(drive).upper()] = row
        return table
    if kind == "path":
        if isinstance(value, str) and value:
            return value
        raise ValueError("비어 있지 않은 경로 문자열이 필요합니다.")
    if kind == "legacy_int":
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        raise ValueError("정수 값이 필요합니다.")
    if isinstance(value, str):
        return value
    raise ValueError("문자열 값이 필요합니다.")


def _drive_row(drive, limits) -> tuple[dict, str]:
    """One drive's limits and '', or {} and why they cannot be used.

    Returns the reason instead of raising it: these texts reach the settings
    screen, and text taken from an exception object must not.
    """
    if not re.fullmatch("[A-Za-z]", str(drive)) or not isinstance(limits, dict):
        return {}, "드라이브 문자 하나와 그 기준 표가 필요합니다."
    row = {}
    for name, number in limits.items():
        if name not in DISK_LIMIT_KEYS or isinstance(number, bool) or not isinstance(number, (int, float)):
            return {}, "드라이브 기준의 이름 또는 값이 올바르지 않습니다."
        low, high = DISK_LIMIT_KEYS[name]
        if not low <= number <= high:
            return {}, f"{name}는 {low:g}~{high:g} 범위가 필요합니다."
        row[name] = number
    return row, ""


def load_drive_table(value, drives: list[str]) -> tuple[dict, list[str]]:
    """Per-drive limits from a hand-written file: one bad table costs only that drive."""
    if not isinstance(value, dict):
        return {}, ["disk_thresholds: 드라이브별 표가 필요합니다. 예: [disk_thresholds.E]"]
    table: dict = {}
    problems: list[str] = []
    monitored = {str(drive).upper() for drive in drives}
    for drive, limits in value.items():
        limits, problem = _drive_row(drive, limits)
        if problem:
            problems.append(f"disk_thresholds.{drive}: {problem} 이 드라이브는 공통 기준을 사용합니다.")
            continue
        letter = str(drive).upper()
        if letter in table:
            problems.append(f"disk_thresholds.{drive}: 같은 드라이브의 표가 둘입니다. 나중 것을 사용합니다.")
        if letter not in monitored:
            problems.append(f"disk_thresholds.{drive}: disk_drives에 없는 드라이브라 사용되지 않습니다.")
        table[letter] = limits
    return table, problems


def drive_limit_problem(settings: "Settings", drive: str, changes: dict | None = None) -> str:
    """Why this drive's resolved limits are inconsistent, or ''."""
    values = {name: getattr(settings, name) for name in (
        "warning_disk_free_percent", "critical_disk_free_percent",
        "warning_disk_free_gib", "critical_disk_free_gib")}
    values.update(changes or {})
    row = settings.disk_thresholds.get(drive, {})
    warning = row.get("warning_free_percent", values["warning_disk_free_percent"])
    critical = row.get("critical_free_percent", values["critical_disk_free_percent"])
    warning_gib = row.get("warning_free_gib", values["warning_disk_free_gib"])
    critical_gib = row.get("critical_free_gib", values["critical_disk_free_gib"])
    if warning <= critical:
        return f"{drive}: Warning 비율({warning:g}%)이 Critical({critical:g}%)보다 커야 합니다."
    if warning_gib > 0 and critical_gib > 0 and warning_gib <= critical_gib:
        return f"{drive}: Warning 용량 하한({warning_gib:g} GiB)이 Critical({critical_gib:g} GiB)보다 커야 합니다."
    return ""


def _toml_literal(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    return json.dumps(value, ensure_ascii=False)


def check_relations(settings: "Settings", key: str, value) -> None:
    """Raise ValueError when setting key=value breaks a CONFIG_RELATIONS pair."""
    for bigger, smaller in CONFIG_RELATIONS:
        if key not in (bigger, smaller):
            continue
        left = value if key == bigger else getattr(settings, bigger)
        right = value if key == smaller else getattr(settings, smaller)
        if isinstance(left, (int, float)) and isinstance(right, (int, float)) and left <= right:
            raise ValueError(f"{bigger}({left:g})는 {smaller}({right:g})보다 커야 합니다.")
    for bigger, smaller in CONFIG_OPTIONAL_RELATIONS:
        if key not in (bigger, smaller):
            continue
        left = value if key == bigger else getattr(settings, bigger)
        right = value if key == smaller else getattr(settings, smaller)
        if left > 0 and right > 0 and left <= right:
            raise ValueError(f"{bigger}({left:g})는 {smaller}({right:g})보다 커야 합니다. 0은 사용 안 함입니다.")
    if key in ("warning_disk_free_percent", "critical_disk_free_percent",
               "warning_disk_free_gib", "critical_disk_free_gib"):
        # A common value must not silently cancel a drive's own table at the next load.
        for drive in sorted(settings.disk_thresholds):
            problem = drive_limit_problem(settings, drive, {key: value})
            if problem:
                raise ValueError(f"이 값은 드라이브별 기준과 맞지 않습니다. disk_thresholds.{problem}")


def write_config_value(path: Path, key: str, value) -> None:
    """Set one root-level key in config.toml, preserving the rest of the file.

    Replaces the first root-level `key =` line only. A regex substitution
    would also hit a same-named key inside a [table] or a multiline string,
    and a naive append lands inside the last table instead of the root scope.
    """
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    line = f"{key} = {_toml_literal(value)}"
    lines = text.splitlines(keepends=True)
    # TOML allows the same bare key to be written quoted: "key" or 'key'.
    key_line = re.compile(rf"""(?:{re.escape(key)}|"{re.escape(key)}"|'{re.escape(key)}')\s*=""")
    in_table = False
    replaced = False
    for index, existing in enumerate(lines):
        stripped = existing.lstrip()
        if not stripped.strip() or stripped.startswith("#"):
            continue
        if stripped.startswith("["):
            in_table = True
            continue
        if not in_table and key_line.match(stripped):
            lines[index] = line + "\n"
            replaced = True
            break
    if not replaced:
        insert_at = next(
            (i for i, existing in enumerate(lines) if existing.lstrip().startswith("[")),
            len(lines),
        )
        lines.insert(insert_at, line + "\n")
    new_text = "".join(lines)
    try:
        parsed = tomllib.loads(new_text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"설정 파일이 손상되어 있습니다: {exc}") from None
    if parsed.get(key) != value:
        raise ValueError(f"{key} 치환 결과를 확인할 수 없습니다. {path}를 직접 수정하세요.")
    atomic.write_text(path, new_text, mode=0o644)


def validate_batch_relations(
    settings: "Settings",
    changes: dict[str, Any],
    disk_thresholds: dict[str, dict[str, float]] | None = None,
) -> None:
    """Validate all CONFIG_RELATIONS, CONFIG_OPTIONAL_RELATIONS, and per-drive
    limits against the combined proposed settings state."""
    from dataclasses import replace
    proposed_disks = {k: dict(v) for k, v in settings.disk_thresholds.items()}
    if disk_thresholds is not None:
        for drive, row in disk_thresholds.items():
            letter = str(drive).upper()
            if not row:
                proposed_disks.pop(letter, None)
            else:
                proposed_disks[letter] = dict(row)
    proposed = replace(settings, **{k: v for k, v in changes.items() if hasattr(settings, k)},
                       disk_thresholds=proposed_disks)
    for bigger, smaller in CONFIG_RELATIONS:
        left = getattr(proposed, bigger)
        right = getattr(proposed, smaller)
        if isinstance(left, (int, float)) and isinstance(right, (int, float)) and left <= right:
            raise ValueError(f"{bigger}({left:g})는 {smaller}({right:g})보다 커야 합니다.")
    for bigger, smaller in CONFIG_OPTIONAL_RELATIONS:
        left = getattr(proposed, bigger)
        right = getattr(proposed, smaller)
        if left > 0 and right > 0 and left <= right:
            raise ValueError(f"{bigger}({left:g})는 {smaller}({right:g})보다 커야 합니다. 0은 사용 안 함입니다.")
    for drive in sorted(proposed.disk_thresholds):
        problem = drive_limit_problem(proposed, drive)
        if problem:
            raise ValueError(f"드라이브별 기준이 맞지 않습니다. disk_thresholds.{problem}")


def _set_root_key_in_lines(lines: list[str], key: str, value: Any) -> list[str]:
    line = f"{key} = {_toml_literal(value)}"
    key_line = re.compile(rf"""(?:{re.escape(key)}|"{re.escape(key)}"|'{re.escape(key)}')\s*=""")
    in_table = False
    replaced = False
    for index, existing in enumerate(lines):
        stripped = existing.lstrip()
        if not stripped.strip() or stripped.startswith("#"):
            continue
        if stripped.startswith("["):
            in_table = True
            continue
        if not in_table and key_line.match(stripped):
            lines[index] = line + "\n"
            replaced = True
            break
    if not replaced:
        insert_at = next(
            (i for i, existing in enumerate(lines) if existing.lstrip().startswith("[")),
            len(lines),
        )
        lines.insert(insert_at, line + "\n")
    return lines


def _set_disk_table_in_lines(lines: list[str], drive: str, limits: dict[str, float]) -> list[str]:
    """Replace, insert, or remove a `[disk_thresholds.<DRIVE>]` section."""
    header_re = re.compile(rf"""^\[\s*disk_thresholds\.{re.escape(drive)}\s*\]\s*(?:#.*)?$""", re.IGNORECASE)
    out: list[str] = []
    skip = False
    for existing in lines:
        stripped = existing.lstrip()
        if stripped.startswith("["):
            if header_re.match(stripped.strip()):
                skip = True
                continue
            skip = False
        if not skip:
            out.append(existing)
    if limits:
        if out and not out[-1].endswith("\n"):
            out[-1] += "\n"
        if out and out[-1].strip():
            out.append("\n")
        out.append(f"[disk_thresholds.{drive}]\n")
        for k, v in limits.items():
            out.append(f"{k} = {_toml_literal(v)}\n")
    return out


def write_config_batch(
    path: Path,
    changes: dict[str, Any],
    disk_thresholds: dict[str, dict[str, float]] | None = None,
) -> None:
    """Atomically apply multiple root keys and/or [disk_thresholds.<drive>] overrides."""
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    lines = text.splitlines(keepends=True)
    for key, value in changes.items():
        lines = _set_root_key_in_lines(lines, key, value)
    if disk_thresholds is not None:
        for drive, limits in sorted(disk_thresholds.items()):
            lines = _set_disk_table_in_lines(lines, str(drive).upper(), limits)
    new_text = "".join(lines)
    try:
        parsed = tomllib.loads(new_text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"설정 파일이 손상되어 있습니다: {exc}") from None
    for key, value in changes.items():
        if parsed.get(key) != value:
            raise ValueError(f"{key} 치환 결과를 확인할 수 없습니다. {path}를 직접 수정하세요.")
    if disk_thresholds is not None:
        parsed_disks = parsed.get("disk_thresholds") if isinstance(parsed.get("disk_thresholds"), dict) else {}
        for drive, limits in disk_thresholds.items():
            letter = str(drive).upper()
            actual = parsed_disks.get(letter) or parsed_disks.get(letter.lower()) or {}
            if limits:
                if actual != limits:
                    raise ValueError(f"disk_thresholds.{letter} 치환 결과를 확인할 수 없습니다.")
            elif actual:
                raise ValueError(f"disk_thresholds.{letter} 제거 결과를 확인할 수 없습니다.")
    atomic.write_text(path, new_text, mode=0o644)


@dataclass(slots=True)
class Settings:
    interval_seconds: int = 15
    history_interval_seconds: int = 60
    incident_samples_enabled: bool = True
    retention_days: int = 14
    reminder_cooldown_seconds: int = 21600
    critical_reminder_seconds: int = 900
    critical_downgrade_sustain_seconds: int = 120
    escalation_cooldown_seconds: int = 7200
    # Quiet hours window, e.g. "23-08" or "23:30-07:15".
    alert_quiet_hours: str = ""
    # Quiet hours Gmail mode: defer_except_emergency | defer_all | off
    email_quiet_mode: str = "defer_except_emergency"
    email_daily_limit: int = 6
    email_burst_window_seconds: int = 300
    email_critical_reminder_seconds: int = 7200
    email_recovery_notifications: bool = False
    # By default Warning routes to instant channels (excluding Gmail); Critical uses all enabled channels.
    alert_routing_warning: str = "push,windows_toast,discord,webhook"
    alert_routing_critical: str = ""
    email_heartbeat_enabled: bool = False
    email_heartbeat_minute: int = 0
    # Retained for compatibility with existing configuration files. Heartbeats
    # are scheduled by email_heartbeat_minute instead of elapsed seconds.
    email_heartbeat_interval_seconds: int = 3600
    recovery_notifications: bool = True
    recovery_sustain_seconds: int = 120
    project_roots: list[str] = field(default_factory=lambda: ["~/projects"])

    warning_available_gib: float = 4.0
    critical_available_gib: float = 2.0
    warning_available_sustain_seconds: int = 30
    warning_psi_some_avg60: float = 2.0
    critical_psi_full_avg60: float = 20.0
    critical_psi_full_low_ram_avg60: float = 1.0
    critical_psi_full_low_ram_available_gib: float = 4.0
    warning_psi_sustain_seconds: int = 300
    critical_psi_sustain_seconds: int = 30
    warning_swap_out_mib_per_minute: float = 256.0
    warning_swap_out_max_available_gib: float = 6.0
    warning_swap_out_sustain_seconds: int = 30
    process_warning_sustain_seconds: int = 120
    session_observe_rss_gib: float = 4.0
    session_warning_rss_gib: float = 6.0
    mcp_observe_rss_gib: float = 3.0
    mcp_warning_rss_gib: float = 5.0
    stale_session_hours: float = 48.0

    disk_drives: list[str] = field(default_factory=lambda: ["C", "D", "E"])
    disk_refresh_seconds: int = 60
    host_memory_refresh_seconds: int = 60
    warning_disk_free_percent: float = 20.0
    critical_disk_free_percent: float = 10.0
    # Percent alone alerts too early on large drives: with a floor set, the
    # free space must also be under it. 0 keeps the percent-only rule.
    warning_disk_free_gib: float = 0.0
    critical_disk_free_gib: float = 0.0
    # Windows itself can run short while WSL still reports free memory. These
    # use the host snapshot; 0 switches a level off.
    warning_host_available_gib: float = 2.0
    critical_host_available_gib: float = 1.0
    # Require Windows commit pressure (>= 80%) for host_ram alerts unless RAM drops below the extreme floor.
    host_ram_pressure_commit_percent: float = 80.0
    host_ram_critical_floor_gib: float = 0.5
    warning_host_commit_percent: float = 90.0
    critical_host_commit_percent: float = 97.0
    host_alert_sustain_seconds: int = 120
    # Per-drive replacements, e.g. {"E": {"warning_free_percent": 5}}.
    disk_thresholds: dict = field(default_factory=dict)
    wsl_vhd_path: str = ""

    windows_toast_enabled: bool = True
    gmail_enabled: bool = True
    discord_enabled: bool = True
    webhook_enabled: bool = False
    push_enabled: bool = True
    weekly_report_enabled: bool = True
    weekly_report_weekday: int = 0
    weekly_report_hour: int = 9
    toast_app_id: str = "Microsoft.WindowsTerminal_8wekyb3d8bbwe!App"

    state_dir: str = "~/.local/state/wsl-resource-guard"
    config_path: Path = field(default_factory=default_config_path)
    secrets_path: Path = field(default_factory=default_secrets_path)
    # Why a file value was ignored; the default was kept in its place.
    load_warnings: list[str] = field(default_factory=list, repr=False, compare=False)

    @classmethod
    def load(cls, path: Path | None = None) -> "Settings":
        config_path = (path or default_config_path()).expanduser()
        settings = cls(config_path=config_path, secrets_path=default_secrets_path())
        if not config_path.exists():
            return settings
        raw = tomllib.loads(read_text(config_path, max_bytes=1024 * 1024))
        defaults = cls()
        for key, value in raw.items():
            if key not in CONFIG_RULES and key not in STRUCTURED_KEYS:
                settings.load_warnings.append(f"{key}: 알 수 없는 설정이라 무시합니다.")
                continue
            if key == "disk_thresholds":
                continue  # Checked per drive below, once disk_drives is known.
            try:
                setattr(settings, key, coerce_config_value(key, value))
            except ValueError:
                settings.load_warnings.append(f"{key}: 값의 형식 또는 범위가 올바르지 않습니다. 기본값 {getattr(defaults, key)!r}을 사용합니다.")
        for bigger, smaller in CONFIG_RELATIONS:
            if getattr(settings, bigger) <= getattr(settings, smaller):
                for key in (bigger, smaller):
                    setattr(settings, key, getattr(defaults, key))
                settings.load_warnings.append(f"{bigger}는 {smaller}보다 커야 합니다. 두 값 모두 기본값을 사용합니다.")
        for bigger, smaller in CONFIG_OPTIONAL_RELATIONS:
            if 0 < getattr(settings, bigger) <= getattr(settings, smaller):
                for key in (bigger, smaller):
                    setattr(settings, key, getattr(defaults, key))
                settings.load_warnings.append(f"{bigger}는 {smaller}보다 커야 합니다. 두 값 모두 기본값을 사용합니다.")
        if "disk_thresholds" in raw:
            settings.disk_thresholds, problems = load_drive_table(raw["disk_thresholds"], settings.disk_drives)
            settings.load_warnings.extend(problems)
        for drive in sorted(settings.disk_thresholds):
            problem = drive_limit_problem(settings, drive)
            if problem:
                del settings.disk_thresholds[drive]
                settings.load_warnings.append(f"disk_thresholds.{problem} 이 드라이브는 공통 기준을 사용합니다.")
        return settings

    @property
    def state_path(self) -> Path:
        return Path(self.state_dir).expanduser()

    def load_secrets(self) -> dict[str, str]:
        path = self.secrets_path
        try:
            data: Any = json.loads(read_text(path, max_bytes=1024 * 1024))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(key): str(value) for key, value in data.items() if isinstance(value, (str, int, float))}


def load_daemon_settings(path: Path | None = None) -> Settings:
    """Settings for `wrg run`. Never raises: the guard keeps monitoring on defaults."""
    try:
        return Settings.load(path)
    except (OSError, ValueError) as exc:
        # Includes TOML syntax, UTF-8 decoding, and parser numeric limits.
        settings = Settings(config_path=(path or default_config_path()).expanduser())
        settings.load_warnings.append(f"설정 파일을 읽지 못해 모든 기본값을 사용합니다: {type(exc).__name__}")
        return settings
