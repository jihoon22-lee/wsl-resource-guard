"""Read-only 14-day threshold and email-policy simulator over history.db.

Replays recorded resource_samples against current vs proposed Settings so the
owner can see projected incidents and Gmail counts before applying changes.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import replace
from datetime import datetime
from pathlib import Path
import time
from typing import Any

from .config import (
    CONFIG_RULES,
    Settings,
    allowed_channels_for_severity,
    coerce_config_value,
    validate_batch_relations,
)
from .daemon import in_quiet_hours
from .metrics import KIB_PER_GIB
from .storage import OwnerHistoryDB, _open_db

_RECURRENCE_WINDOW = 1800.0


def _load_replay_rows(state_path: Path, since: float) -> list[tuple]:
    if not OwnerHistoryDB.exists(state_path):
        return []
    db_path = OwnerHistoryDB(state_path).path
    conn = _open_db(db_path, readonly=True)
    conn.row_factory = None
    try:
        return conn.execute(
            """SELECT ts, mem_available_kib, psi_some_avg60, psi_full_avg60,
                      swap_out_mib_per_minute, oom_kills,
                      host_avail_bytes, host_commit_used, host_commit_limit, host_observed_at
               FROM resource_samples
               WHERE ts >= ?
               ORDER BY ts ASC""",
            (since,),
        ).fetchall()
    finally:
        conn.close()


def _simulate_once(rows: list[tuple], settings: Settings) -> dict[str, Any]:
    """Replay resource_samples with sustain, hysteresis, cooldown, routing, burst, quiet, and daily cap."""
    gmail_warn_allowed = settings.gmail_enabled and (
        (allowed := allowed_channels_for_severity(settings, "warning")) is None or "gmail" in allowed
    )
    gmail_crit_allowed = settings.gmail_enabled and (
        (allowed := allowed_channels_for_severity(settings, "critical")) is None or "gmail" in allowed
    )
    burst_window = max(0, int(settings.email_burst_window_seconds))
    daily_limit = max(1, int(settings.email_daily_limit))
    quiet_spec = settings.alert_quiet_hours
    quiet_mode = settings.email_quiet_mode
    esc_cooldown = max(settings.critical_reminder_seconds, settings.escalation_cooldown_seconds)
    email_crit_rem = max(settings.critical_reminder_seconds, settings.email_critical_reminder_seconds)
    downgrade_sustain = max(0, int(settings.critical_downgrade_sustain_seconds))
    host_sustain = max(0, int(settings.host_alert_sustain_seconds))
    commit_gate = float(settings.host_ram_pressure_commit_percent)
    host_floor = (
        min(settings.critical_host_available_gib, settings.host_ram_critical_floor_gib)
        if settings.critical_host_available_gib > 0 and settings.host_ram_critical_floor_gib > 0
        else 0.0
    )

    cond_since: dict[str, float] = {}
    sustained_crit: set[str] = set()
    clear_since: dict[str, float] = {}
    # Active/recent incidents keyed by cause family ('available_ram', 'psi_some', 'psi_full', 'swap_out', 'oom_kill', 'host_ram', 'host_commit').
    open_inc: dict[str, dict[str, Any]] = {}
    recent_resolved: dict[str, dict[str, Any]] = {}

    prev_oom: int | None = None
    prev_ts: float | None = None

    total_incidents = 0
    critical_incidents = 0
    cause_incidents: Counter[str] = Counter()
    cause_emails: Counter[str] = Counter()
    emails_by_day: Counter[str] = Counter()
    total_emails = 0

    cur_day = ""
    day_sent = 0
    last_email_at = 0.0
    buffer_items: list[tuple[str, bool]] = []  # (cause, quiet_deferred)

    def _record_email(ts: float, cause_tag: str) -> None:
        nonlocal total_emails, day_sent, last_email_at
        total_emails += 1
        day_sent += 1
        last_email_at = ts
        emails_by_day[cur_day] += 1
        cause_emails[cause_tag] += 1

    for row in rows:
        ts, mem_avail_kib, psi_some, psi_full, swap_out, oom_kills, h_avail, h_cused, h_climit, h_obs = row
        ts = float(ts)
        gap = prev_ts is None or ts < prev_ts or (ts - prev_ts) > 600.0
        if gap:
            cond_since.clear()
            sustained_crit.clear()
            clear_since.clear()

        day = datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%d")
        if day != cur_day:
            cur_day = day
            day_sent = 0

        in_quiet = in_quiet_hours(ts, quiet_spec)
        in_burst = burst_window > 0 and last_email_at > 0 and 0 <= ts - last_email_at < burst_window

        # Flush eligible buffered emails first.
        if buffer_items:
            rem_buf: list[tuple[str, bool]] = []
            flushed: list[str] = []
            for b_cause, q_def in buffer_items:
                if q_def and in_quiet and quiet_mode != "off":
                    rem_buf.append((b_cause, q_def))
                elif not q_def and (in_burst or (in_quiet and quiet_mode != "off")):
                    rem_buf.append((b_cause, q_def))
                else:
                    flushed.append(b_cause)
            buffer_items = rem_buf
            if flushed and day_sent < daily_limit:
                _record_email(ts, flushed[0] if len(flushed) == 1 else "digest")
                in_burst = burst_window > 0

        # Evaluate candidate conditions on this sample.
        raw_conds: list[tuple[str, str, int, float]] = []  # (key, sev, sustain, ref_ts)
        avail_gib = (mem_avail_kib / KIB_PER_GIB) if mem_avail_kib is not None else None
        if avail_gib is not None:
            ram_margin = (
                min(0.5, max(0.1, (settings.warning_available_gib - settings.critical_available_gib) * 0.25))
                if "critical.available_ram" in sustained_crit and settings.warning_available_gib > settings.critical_available_gib
                else 0.0
            )
            if avail_gib <= settings.critical_available_gib + ram_margin:
                raw_conds.append(("critical.available_ram", "critical", 0, ts))
            elif avail_gib <= settings.warning_available_gib:
                raw_conds.append(("warning.available_ram", "warning", settings.warning_available_sustain_seconds, ts))

        crit_psi = False
        if psi_full is not None:
            psi_thresh = settings.critical_psi_full_avg60 * 0.85 if "critical.psi_full" in sustained_crit else settings.critical_psi_full_avg60
            if psi_full >= psi_thresh:
                crit_psi = True
                raw_conds.append(("critical.psi_full", "critical", settings.critical_psi_sustain_seconds, ts))
            elif (avail_gib is not None and psi_full >= settings.critical_psi_full_low_ram_avg60
                  and avail_gib <= settings.critical_psi_full_low_ram_available_gib):
                crit_psi = True
                raw_conds.append(("critical.psi_full_low_ram", "critical", settings.critical_psi_sustain_seconds, ts))
        if not crit_psi and psi_some is not None and psi_some >= settings.warning_psi_some_avg60:
            raw_conds.append(("warning.psi_some", "warning", settings.warning_psi_sustain_seconds, ts))

        if (swap_out is not None and avail_gib is not None
                and swap_out >= settings.warning_swap_out_mib_per_minute
                and avail_gib <= settings.warning_swap_out_max_available_gib):
            raw_conds.append(("warning.swap_out", "warning", settings.warning_swap_out_sustain_seconds, ts))

        if prev_oom is not None and oom_kills is not None and oom_kills > prev_oom:
            raw_conds.append(("critical.oom_kill", "critical", 0, ts))
        prev_oom = oom_kills

        # Windows host conditions (with v0.5 commit gate & extreme floor).
        if h_obs is not None:
            h_ref = min(float(h_obs), ts)
            commit_pct = (h_cused / h_climit * 100.0) if (h_cused is not None and h_climit and h_climit > 0) else None
            if h_avail is not None:
                hgib = h_avail / 2**30
                gate_ok = commit_gate <= 0 or commit_pct is None or commit_pct >= commit_gate
                h_margin = (
                    min(0.5, max(0.1, (settings.warning_host_available_gib - settings.critical_host_available_gib) * 0.25))
                    if "critical.host_ram" in sustained_crit and settings.warning_host_available_gib > settings.critical_host_available_gib > 0
                    else 0.0
                )
                crit_lim = settings.critical_host_available_gib + h_margin if settings.critical_host_available_gib > 0 else 0.0
                warn_lim = settings.warning_host_available_gib
                if gate_ok:
                    if crit_lim > 0 and hgib <= crit_lim:
                        raw_conds.append(("critical.host_ram", "critical", host_sustain, h_ref))
                    if warn_lim > 0 and hgib <= warn_lim:
                        raw_conds.append(("warning.host_ram", "warning", host_sustain, h_ref))
                else:
                    fl_lim = host_floor + (min(0.15, host_floor * 0.25) if "critical.host_ram" in sustained_crit and host_floor > 0 else 0.0)
                    if fl_lim > 0 and hgib <= fl_lim:
                        raw_conds.append(("critical.host_ram", "critical", host_sustain, h_ref))
            if commit_pct is not None:
                c_margin = (
                    min(2.0, max(0.5, (settings.critical_host_commit_percent - settings.warning_host_commit_percent) * 0.25))
                    if "critical.host_commit" in sustained_crit and settings.critical_host_commit_percent > settings.warning_host_commit_percent > 0
                    else 0.0
                )
                cc = settings.critical_host_commit_percent - c_margin if settings.critical_host_commit_percent > 0 else 0.0
                if cc > 0 and commit_pct >= cc:
                    raw_conds.append(("critical.host_commit", "critical", host_sustain, h_ref))
                if settings.warning_host_commit_percent > 0 and commit_pct >= settings.warning_host_commit_percent:
                    raw_conds.append(("warning.host_commit", "warning", host_sustain, h_ref))

        # Apply critical downgrade hysteresis.
        next_clear: dict[str, float] = {}
        if downgrade_sustain > 0 and sustained_crit:
            raw_keys = {k for k, _, _, _ in raw_conds}
            warn_map = {k.split(".", 1)[1]: ref for k, sev, _, ref in raw_conds if sev == "warning"}
            for ck in sustained_crit:
                if ck in raw_keys:
                    continue
                suf = ck.split(".", 1)[1]
                if suf in warn_map:
                    ref = warn_map[suf]
                    st = clear_since.get(ck, ref)
                    if ref - st < downgrade_sustain:
                        next_clear[ck] = st
                        raw_conds.append((ck, "critical", 0, ref))
        clear_since = next_clear

        # Sustain tracking.
        next_since: dict[str, float] = {}
        sustained: dict[str, str] = {}  # cause -> severity
        for key, sev, sus, ref in raw_conds:
            started = cond_since.get(key, ref)
            if started > ref:
                started = ref
            next_since[key] = started
            if ref - started >= sus:
                cause = key.split(".", 1)[1]
                if cause not in sustained or sev == "critical":
                    sustained[cause] = sev
        cond_since = next_since
        sustained_crit = {f"critical.{c}" for c, s in sustained.items() if s == "critical"}

        # Incident lifecycle & Gmail emission for this tick.
        tick_gmail_events: list[tuple[str, str, bool]] = []  # (cause, severity, emergency)
        for cause, sev in sustained.items():
            inc = open_inc.get(cause)
            if inc is None and cause in recent_resolved:
                rec = recent_resolved[cause]
                if ts - rec["resolved_at"] < _RECURRENCE_WINDOW:
                    inc = open_inc[cause] = recent_resolved.pop(cause)
                else:
                    recent_resolved.pop(cause, None)
            if inc is None:
                inc = {"severity": sev, "last_crit": ts if sev == "critical" else 0.0,
                       "last_email": 0.0, "gmail_notified": False, "had_crit": sev == "critical"}
                open_inc[cause] = inc
                total_incidents += 1
                cause_incidents[cause] += 1
                if sev == "critical":
                    critical_incidents += 1
                if (sev == "critical" and gmail_crit_allowed) or (sev == "warning" and gmail_warn_allowed):
                    tick_gmail_events.append((cause, sev, sev == "critical" and cause in ("oom_kill", "available_ram")))
                    inc["last_email"] = ts
                    inc["gmail_notified"] = True
            else:
                escalated = sev == "critical" and inc["severity"] != "critical"
                inc["severity"] = sev
                if escalated:
                    if not inc["had_crit"]:
                        inc["had_crit"] = True
                        critical_incidents += 1
                    recent_c = inc["last_crit"] > 0 and (ts - inc["last_crit"]) < esc_cooldown
                    if not recent_c:
                        inc["last_crit"] = ts
                        if gmail_crit_allowed:
                            tick_gmail_events.append((cause, sev, cause in ("oom_kill", "available_ram")))
                            inc["last_email"] = ts
                            inc["gmail_notified"] = True
                elif sev == "critical" and gmail_crit_allowed:
                    if inc["last_email"] > 0 and ts - inc["last_email"] >= email_crit_rem:
                        tick_gmail_events.append((cause, sev, cause in ("oom_kill", "available_ram")))
                        inc["last_email"] = ts
                elif sev == "warning" and gmail_warn_allowed:
                    if inc["last_email"] > 0 and ts - inc["last_email"] >= settings.reminder_cooldown_seconds:
                        if not in_quiet:
                            tick_gmail_events.append((cause, sev, False))
                            inc["last_email"] = ts

        # Resolve inactive incidents; emit recovery email only if enabled and gmail was notified.
        for cause in list(open_inc):
            if cause not in sustained:
                inc = open_inc[cause]
                norm = inc.get("normal_since")
                if norm is None:
                    inc["normal_since"] = ts
                elif ts - norm >= settings.recovery_sustain_seconds:
                    inc["resolved_at"] = ts
                    recent_resolved[cause] = open_inc.pop(cause)
            else:
                open_inc[cause].pop("normal_since", None)

        for cause in list(recent_resolved):
            rec = recent_resolved[cause]
            if ts - rec["resolved_at"] >= _RECURRENCE_WINDOW:
                recent_resolved.pop(cause)
                if settings.recovery_notifications and settings.email_recovery_notifications and rec.get("gmail_notified"):
                    tick_gmail_events.append((cause, "recovery", False))

        # Apply Gmail guardrails to events triggered on this tick.
        immediate_causes: list[str] = []
        for cause, _sev, emergency in tick_gmail_events:
            if day_sent >= daily_limit:
                continue
            q_defer = in_quiet and (
                quiet_mode == "defer_all" or (quiet_mode == "defer_except_emergency" and not emergency)
            )
            if q_defer:
                buffer_items.append((cause, True))
                continue
            if in_burst and not emergency:
                buffer_items.append((cause, False))
                continue
            immediate_causes.append(cause)

        if immediate_causes and day_sent < daily_limit:
            _record_email(ts, immediate_causes[0] if len(immediate_causes) == 1 else "digest")
        prev_ts = ts

    span_days = max(1.0, (rows[-1][0] - rows[0][0]) / 86400.0) if len(rows) >= 2 else 1.0
    peak_day = max(emails_by_day.values(), default=0)
    return {
        "incidents": total_incidents,
        "critical_incidents": critical_incidents,
        "estimated_emails": total_emails,
        "daily_avg_emails": round(total_emails / span_days, 2),
        "peak_day_emails": peak_day,
        "by_cause_incidents": dict(cause_incidents.most_common(10)),
        "by_cause_emails": dict(cause_emails.most_common(10)),
    }


def simulate_alert_policy(
    state_path: Path,
    current_settings: Settings,
    proposed_changes: dict[str, Any] | None = None,
    *,
    days: int = 14,
    now: float | None = None,
) -> dict[str, Any]:
    """Compare current Settings vs proposed overrides over the last `days` of history.db."""
    days = max(1, min(90, int(days)))
    typed_changes: dict[str, Any] = {}
    for key, val in (proposed_changes or {}).items():
        if key not in CONFIG_RULES:
            raise ValueError(f"{key}: 알 수 없는 설정 키입니다.")
        typed_changes[key] = coerce_config_value(key, val)
    if typed_changes:
        validate_batch_relations(current_settings, typed_changes)
    proposed_settings = replace(current_settings, **typed_changes) if typed_changes else current_settings
    current_now = time.time() if now is None else now
    rows = _load_replay_rows(state_path, current_now - days * 86400)
    cur_res = _simulate_once(rows, current_settings)
    prop_res = _simulate_once(rows, proposed_settings) if typed_changes else dict(cur_res)
    cur_emails = cur_res["estimated_emails"]
    prop_emails = prop_res["estimated_emails"]
    reduction = round((1.0 - prop_emails / cur_emails) * 100.0, 1) if cur_emails > 0 else 0.0
    return {
        "days": days,
        "sample_count": len(rows),
        "applied_changes": typed_changes,
        "current": cur_res,
        "proposed": prop_res,
        "delta_emails": prop_emails - cur_emails,
        "reduction_percent": reduction,
    }
