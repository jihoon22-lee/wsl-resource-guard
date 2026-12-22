"""Tests for v0.5.0 email guardrails, host_ram commit pressure gate, hysteresis, and bug fixes."""
from __future__ import annotations

import asyncio
from datetime import datetime
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from wsl_resource_guard import daemon, incidents, reporting
from wsl_resource_guard.config import Settings, validate_web_routing
from wsl_resource_guard.delivery import Delivery
from wsl_resource_guard.metrics import SystemMetrics
from wsl_resource_guard.notifications import NotificationResult
from wsl_resource_guard.processes import ProcessSnapshot
from wsl_resource_guard.webapp import _DashboardRoutes, _StreamHub


def _snap() -> ProcessSnapshot:
    return ProcessSnapshot(processes={}, sessions=[], project_usage=[], root_for_pid={}, provider_for_root={})


def _metrics(ts: float, *, wsl_avail_gib: float = 10.0, host_avail_gib: float | None = None,
             host_commit_pct: float = 65.0, vmmem_gib: float | None = None) -> SystemMetrics:
    host = {}
    if host_avail_gib is not None:
        total = 32 * 2**30
        limit = 64 * 2**30
        host = {
            "schema": 1,
            "status": "ok",
            "observed_at": ts,
            "attempted_at": ts,
            "memory": {
                "total_bytes": total,
                "available_bytes": int(host_avail_gib * 2**30),
                "commit_used_bytes": int(limit * host_commit_pct / 100.0),
                "commit_limit_bytes": limit,
            },
            "vmmem": {"working_set_bytes": int(vmmem_gib * 2**30)} if vmmem_gib is not None else None,
        }
    return SystemMetrics(
        timestamp=ts,
        mem_total_kib=20 * 1024 * 1024,
        mem_available_kib=int(wsl_avail_gib * 1024 * 1024),
        swap_total_kib=8 * 1024 * 1024,
        swap_free_kib=8 * 1024 * 1024,
        psi_some_avg60=0.0,
        psi_full_avg60=0.0,
        psi_status="normal",
        pswpout_pages=0,
        oom_kills=0,
        host=host,
        vmmem_bytes=int(vmmem_gib * 2**30) if vmmem_gib is not None else None,
        vmmem_observed_at=ts if vmmem_gib is not None else 0.0,
    )


class HostRamGateAndHysteresisTests(unittest.TestCase):
    def test_host_ram_commit_gate_blocks_cache_only_false_positives(self) -> None:
        settings = Settings()  # commit gate = 80%, floor = 0.5 GiB
        since: dict[str, float] = {}
        # 0.9 GiB available on Windows, but commit is only 65% and WSL has 10 GiB free -> NO alert!
        for ts in (1000.0, 1060.0, 1120.0, 1180.0):
            ev = daemon.evaluate(_metrics(ts, wsl_avail_gib=10.0, host_avail_gib=0.9, host_commit_pct=65.0, vmmem_gib=16.0),
                                 _snap(), settings, condition_since=since)
            since = ev.condition_since
        self.assertEqual(ev.severity, "normal")
        self.assertEqual(ev.conditions, [])
        self.assertIsNotNone(ev.memory_diagnosis)
        self.assertEqual(ev.memory_diagnosis["kind"], "wsl_cache_starvation")
        self.assertTrue(any("게이트" in obs for obs in ev.observations))

    def test_host_ram_extreme_floor_overrides_commit_gate(self) -> None:
        settings = Settings()  # commit gate = 80%, floor = 0.5 GiB
        since: dict[str, float] = {}
        for ts in (1000.0, 1060.0, 1120.0):
            ev = daemon.evaluate(_metrics(ts, host_avail_gib=0.4, host_commit_pct=60.0),
                                 _snap(), settings, condition_since=since)
            since = ev.condition_since
        self.assertEqual(ev.severity, "critical")
        self.assertEqual([c["key"] for c in ev.conditions], ["critical.host_ram"])

    def test_host_ram_fires_normally_when_commit_exceeds_gate(self) -> None:
        settings = Settings()  # commit gate = 80%
        since: dict[str, float] = {}
        for ts in (1000.0, 1060.0, 1120.0):
            ev = daemon.evaluate(_metrics(ts, host_avail_gib=1.5, host_commit_pct=84.0),
                                 _snap(), settings, condition_since=since)
            since = ev.condition_since
        self.assertEqual(ev.severity, "warning")
        self.assertEqual([c["key"] for c in ev.conditions], ["warning.host_ram"])

    def test_critical_downgrade_hysteresis_holds_brief_rebound(self) -> None:
        settings = Settings(warning_available_gib=4.0, critical_available_gib=2.0,
                            critical_downgrade_sustain_seconds=120)
        # Sustained critical at t=1000.
        ev1 = daemon.evaluate(_metrics(1000.0, wsl_avail_gib=1.5), _snap(), settings)
        self.assertEqual(ev1.severity, "critical")
        sustained = {c["key"] for c in ev1.conditions if c["severity"] == "critical"}
        # Rebounds to 3.0 GiB (above 2.5 hysteresis margin, still in warning <=4.0) at t=1015, 1060, 1105 (<120s).
        clear = ev1.critical_clear_since
        since = ev1.condition_since
        for ts in (1015.0, 1060.0, 1105.0):
            ev = daemon.evaluate(_metrics(ts, wsl_avail_gib=3.0), _snap(), settings,
                                 condition_since=since, previous_critical=sustained,
                                 previous_sustained_critical=sustained, critical_clear_since=clear)
            self.assertEqual(ev.severity, "critical")
            clear = ev.critical_clear_since
            since = ev.condition_since
        # At t=1135 (120s since 1015), downgrade to warning occurs cleanly!
        ev_down = daemon.evaluate(_metrics(1135.0, wsl_avail_gib=3.0), _snap(), settings,
                                  condition_since=since, previous_critical=sustained,
                                  previous_sustained_critical=sustained, critical_clear_since=clear)
        self.assertEqual(ev_down.severity, "warning")


class EmailGuardrailDeliveryTests(unittest.TestCase):
    def _setup_env(self, tmp: str, **overrides):
        root = Path(tmp)
        shared = root / "shared"
        shared.mkdir()
        secrets_path = root / "secrets.json"
        secrets_path.write_text(json.dumps({
            "gmail_to": "owner@example.com",
            "gmail_user": "sender@example.com",
            "gmail_app_password": "app-password",
            "discord_webhook_url": "https://discord.com/api/webhooks/1/tok",
        }))
        opts = dict(
            state_dir=str(root),
            secrets_path=secrets_path,
            windows_toast_enabled=False,
            push_enabled=False,
            gmail_enabled=True,
            discord_enabled=True,
        )
        opts.update(overrides)
        settings = Settings(**opts)
        return root, shared, settings

    def test_default_routes_warning_away_from_gmail_and_skips_gmail_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, shared, settings = self._setup_env(tmp)
            now = 1_790_000_000.0
            inc_store = {
                "version": 1,
                "updated_at": now,
                "incidents": [
                    {"id": "1" * 32, "key": "session:1", "state": "active", "severity": "warning",
                     "revision": 1, "opened_at": now - 60, "observed_at": now, "reason": "세션 6.5 GiB",
                     "transitions": [], "targets": []},
                    {"id": "2" * 32, "key": "available_ram:b1", "state": "active", "severity": "critical",
                     "revision": 1, "opened_at": now - 30, "observed_at": now, "reason": "가용 RAM 1.2 GiB",
                     "transitions": [], "targets": []},
                ],
            }
            incidents.atomic_write(root / "incidents.json", inc_store)
            sent: list[tuple[str, str, str]] = []
            engine = Delivery(settings, shared, clock=lambda: now)
            engine.tick(send=lambda dest, row, *_: (sent.append((dest["channel"], row["state"], row["severity"])) or NotificationResult(dest["channel"], True, "ok")))
            # Warning goes only to discord; critical goes to discord + gmail.
            self.assertEqual(sorted(sent), [("discord", "active", "critical"), ("discord", "active", "warning"), ("gmail", "active", "critical")])
            # Resolve critical incident: discord gets recovery, gmail skips (email_recovery_notifications=False).
            sent.clear()
            now += 60
            inc_store["updated_at"] = now
            inc_store["incidents"][1].update(state="resolved", revision=2, resolved_at=now, observed_at=now, recovery_confirmed_at=now)
            incidents.atomic_write(root / "incidents.json", inc_store)
            engine.tick(send=lambda dest, row, *_: (sent.append((dest["channel"], row["state"], row["severity"])) or NotificationResult(dest["channel"], True, "ok")))
            self.assertEqual(sent, [("discord", "resolved", "critical")])

    def test_downgrade_repeat_preserves_notified_keys_for_recovery(self) -> None:
        """Bug B2 fix: critical->warning repeat must NOT drop gmail from recovery_keys when email_recovery=True."""
        with tempfile.TemporaryDirectory() as tmp:
            root, shared, settings = self._setup_env(
                tmp,
                email_recovery_notifications=True,
                email_burst_window_seconds=0,
                reminder_cooldown_seconds=3600,
                alert_routing_warning="discord",
                alert_routing_critical="discord,gmail",
            )
            clock = [1_790_000_000.0]
            engine = Delivery(settings, shared, clock=lambda: clock[0])
            sent: list[tuple[str, str]] = []
            send_fn = lambda dest, row, *_: (sent.append((dest["channel"], row["state"])) or NotificationResult(dest["channel"], True, "ok"))
            row = {"id": "a" * 32, "key": "available_ram:b1", "state": "active", "severity": "critical",
                   "revision": 1, "opened_at": clock[0], "observed_at": clock[0], "reason": "가용 RAM 1.0 GiB",
                   "transitions": [], "targets": []}
            incidents.atomic_write(root / "incidents.json", {"version": 1, "updated_at": clock[0], "incidents": [row]})
            engine.tick(send=send_fn)
            self.assertEqual(sorted(sent), [("discord", "active"), ("gmail", "active")])
            # Downgrade to warning and wait 1h so warning repeat fires ONLY on discord.
            sent.clear()
            clock[0] += 3660
            row.update(severity="warning", observed_at=clock[0])
            incidents.atomic_write(root / "incidents.json", {"version": 1, "updated_at": clock[0], "incidents": [row]})
            engine.tick(send=send_fn)
            self.assertEqual(sent, [("discord", "active")])
            # Resolve: BOTH discord AND gmail must still be in recovery_keys!
            sent.clear()
            clock[0] += 60
            row.update(state="resolved", revision=2, resolved_at=clock[0], observed_at=clock[0], recovery_confirmed_at=clock[0])
            incidents.atomic_write(root / "incidents.json", {"version": 1, "updated_at": clock[0], "incidents": [row]})
            engine.tick(send=send_fn)
            self.assertEqual(sorted(sent), [("discord", "resolved"), ("gmail", "resolved")])

    def test_burst_coalescing_and_daily_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, shared, settings = self._setup_env(
                tmp, discord_enabled=False, email_burst_window_seconds=300, email_daily_limit=2,
            )
            clock = [datetime(2026, 12, 22, 12, 0, 0).astimezone().timestamp()]
            engine = Delivery(settings, shared, clock=lambda: clock[0])
            emails: list[dict] = []
            send_fn = lambda dest, row, *_: (emails.append(dict(row)) or NotificationResult("gmail", True, "ok"))

            # Incident 1 & 2 fire simultaneously at t=0 -> bundled into 1 single email!
            inc1 = {"id": "1" * 32, "key": "psi_full:b1", "state": "active", "severity": "critical",
                    "revision": 1, "opened_at": clock[0], "observed_at": clock[0], "reason": "PSI 25%", "transitions": [], "targets": []}
            inc2 = {"id": "2" * 32, "key": "host_commit:host", "state": "active", "severity": "critical",
                    "revision": 1, "opened_at": clock[0], "observed_at": clock[0], "reason": "커밋 98%", "transitions": [], "targets": []}
            incidents.atomic_write(root / "incidents.json", {"version": 1, "updated_at": clock[0], "incidents": [inc1, inc2]})
            engine.tick(send=send_fn)
            self.assertEqual(len(emails), 1)
            self.assertEqual(len(emails[0].get("_digest_items", [])), 2)

            # Incident 3 arrives 60s later (inside 300s burst window) -> buffered, NOT sent yet.
            clock[0] += 60
            inc3 = {"id": "3" * 32, "key": "disk.E::host", "state": "active", "severity": "critical",
                    "revision": 1, "opened_at": clock[0], "observed_at": clock[0], "reason": "E: 2%", "transitions": [], "targets": []}
            incidents.atomic_write(root / "incidents.json", {"version": 1, "updated_at": clock[0], "incidents": [inc1, inc2, inc3]})
            engine.tick(send=send_fn)
            self.assertEqual(len(emails), 1)

            # After 300s window closes -> buffer flushes as email #2 (hits daily cap = 2!).
            clock[0] += 250
            for r in (inc1, inc2, inc3):
                r["observed_at"] = clock[0]
            incidents.atomic_write(root / "incidents.json", {"version": 1, "updated_at": clock[0], "incidents": [inc1, inc2, inc3]})
            engine.tick(send=send_fn)
            self.assertEqual(len(emails), 2)
            self.assertTrue(emails[1].get("_cap_reached"))

            # Incident 4 arrives after another 400s -> daily cap reached -> suppressed!
            clock[0] += 400
            inc4 = {"id": "4" * 32, "key": "oom_kill:b1", "state": "active", "severity": "critical",
                    "revision": 1, "opened_at": clock[0], "observed_at": clock[0], "reason": "OOM 1건", "transitions": [], "targets": []}
            incidents.atomic_write(root / "incidents.json", {"version": 1, "updated_at": clock[0], "incidents": [inc1, inc2, inc3, inc4]})
            engine.tick(send=send_fn)
            self.assertEqual(len(emails), 2)

    def test_quiet_hours_defers_non_emergency_and_flushes_morning_digest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, shared, settings = self._setup_env(
                tmp, discord_enabled=False, alert_quiet_hours="23-08", email_quiet_mode="defer_except_emergency",
                email_burst_window_seconds=300,
            )
            night = datetime(2026, 12, 22, 2, 0, 0).astimezone().timestamp()
            morning = datetime(2026, 12, 22, 8, 5, 0).astimezone().timestamp()
            clock = [night]
            engine = Delivery(settings, shared, clock=lambda: clock[0])
            emails: list[dict] = []
            send_fn = lambda dest, row, *_: (emails.append(dict(row)) or NotificationResult("gmail", True, "ok"))

            # Non-emergency Critical (disk) at 02:00 -> deferred until morning.
            disk_inc = {"id": "d" * 32, "key": "disk.E::host", "state": "active", "severity": "critical",
                        "revision": 1, "opened_at": night, "observed_at": night, "reason": "E: 2%", "transitions": [], "targets": []}
            incidents.atomic_write(root / "incidents.json", {"version": 1, "updated_at": night, "incidents": [disk_inc]})
            engine.tick(send=send_fn)
            self.assertEqual(len(emails), 0)

            # Emergency OOM kill at 02:05 -> breaks through immediately!
            clock[0] = night + 300
            oom_inc = {"id": "e" * 32, "key": "oom_kill:b1", "state": "active", "severity": "critical",
                       "revision": 1, "opened_at": clock[0], "observed_at": clock[0], "reason": "OOM kill 1건", "transitions": [], "targets": []}
            incidents.atomic_write(root / "incidents.json", {"version": 1, "updated_at": clock[0], "incidents": [disk_inc, oom_inc]})
            engine.tick(send=send_fn)
            self.assertEqual(len(emails), 1)
            self.assertEqual(emails[0]["key"], "oom_kill:b1")

            # At 08:05 (after quiet hours) -> deferred disk alert flushes as morning summary!
            clock[0] = morning
            disk_inc["observed_at"] = morning
            oom_inc["observed_at"] = morning
            incidents.atomic_write(root / "incidents.json", {"version": 1, "updated_at": morning, "incidents": [disk_inc, oom_inc]})
            engine.tick(send=send_fn)
            self.assertGreaterEqual(len(emails), 2)
            self.assertEqual(emails[1].get("_digest_mode"), "morning")

    def test_web_routing_rejects_disabling_all_active_channels(self) -> None:
        settings = Settings(push_enabled=True, windows_toast_enabled=False, gmail_enabled=True,
                            discord_enabled=False, webhook_enabled=False)
        # Valid: includes at least one enabled channel (push).
        validate_web_routing(settings, "alert_routing_warning", "push")
        # Invalid: selects only disabled channels (discord,webhook).
        with self.assertRaises(ValueError):
            validate_web_routing(settings, "alert_routing_critical", "discord,webhook")


class ReportingAndWebappFixTests(unittest.TestCase):
    def test_weekly_report_uses_unified_incidents_and_includes_host_gpu(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            now = 1_790_000_000.0
            incidents.atomic_write(state / "incidents.json", {
                "version": 1, "updated_at": now,
                "incidents": [
                    {"id": "1" * 32, "key": "available_ram:b1", "state": "resolved", "severity": "critical",
                     "revision": 2, "opened_at": now - 7200, "observed_at": now - 3600, "resolved_at": now - 3600,
                     "reason": "가용 RAM 1.5 GiB", "transitions": [], "targets": []},
                ],
            })
            title, text, _ = reporting.build_weekly_report(state, now)
            self.assertIn("주간 리포트", title)
            self.assertIn("1회 · 누적 1.0시간", text)
            self.assertIn("가용 RAM", text)

    def test_stream_hub_clears_stale_cache_when_last_subscriber_leaves(self) -> None:
        async def run():
            calls = 0
            async def fake_control(payload):
                nonlocal calls
                calls += 1
                return {"seq": calls}
            hub = _StreamHub(fake_control)
            q1 = hub.subscribe(False)
            ev, data = await asyncio.wait_for(q1.get(), timeout=2.0)
            self.assertEqual(ev, "summary")
            self.assertIsNotNone(hub._last_summary)
            hub.unsubscribe(q1)
            self.assertIsNone(hub._last_summary)
            self.assertIsNone(hub._last_metrics)
        asyncio.run(run())

    def test_log_stream_overlap_preserves_legitimate_repeated_lines(self) -> None:
        async def run():
            responses = iter([
                {"text": "line1\nOK\nOK", "fetched_at": 100.0},
                {"text": "OK\nOK\nOK\nline2", "fetched_at": 102.0},
            ])
            routes = _DashboardRoutes(origin="https://test.ts.net", control_fn=lambda _: next(responses),
                                      sleep=lambda _: None, stream_seconds=0.05)
            class _FakeReq:
                def __init__(self):
                    self.calls = 0
                async def is_disconnected(self):
                    self.calls += 1
                    return self.calls > 4
            chunks = []
            async for frame in routes._logs_events(_FakeReq(), "svc", 50, None):
                if frame.startswith("event: chunk"):
                    chunks.append(json.loads(frame.split("data: ", 1)[1]))
            self.assertTrue(chunks)
            # Overlap matched ["OK", "OK"], preserving the NEW repeated "OK" + "line2"!
            self.assertEqual(chunks[0]["text"], "OK\nline2")
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
