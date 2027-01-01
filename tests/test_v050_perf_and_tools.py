"""Tests for v0.5.0 SQLite rollups, storage pruning, polling optimization, pi/omp detection, and alert simulator."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from wsl_resource_guard import cli
from wsl_resource_guard.config import Settings
from wsl_resource_guard.history import alert_episodes, iter_history, memory_attribution, session_history
from wsl_resource_guard.processes import ProcessInfo, detect_provider
from wsl_resource_guard.service_control import Controller
from wsl_resource_guard.simulator import simulate_alert_policy
from wsl_resource_guard.storage import OwnerHistoryDB, _open_db

try:
    from starlette.testclient import TestClient
    from wsl_resource_guard.web_server import _UnixTransportASGI
    from wsl_resource_guard.webapp import create_app
except ImportError:
    create_app = None


def _sample_record(ts: float, *, mem_avail_kib: int = 8 * 1024 * 1024, severity: str = "normal",
                   reasons: list[str] | None = None, host_avail_bytes: int | None = None,
                   host_commit_used: int | None = None, host_commit_limit: int | None = None,
                   projects: list[dict] | None = None, sessions: list[dict] | None = None) -> dict:
    host = {}
    if host_avail_bytes is not None:
        host = {
            "observed_at": ts,
            "status": "ok",
            "memory": {
                "available_bytes": host_avail_bytes,
                "total_bytes": 32 * 2**30,
                "commit_used_bytes": host_commit_used,
                "commit_limit_bytes": host_commit_limit,
            },
        }
    return {
        "timestamp": ts,
        "severity": severity,
        "reasons": reasons or [],
        "metrics": {
            "mem_available_kib": mem_avail_kib,
            "mem_total_kib": 20 * 1024 * 1024,
            "swap_total_kib": 8 * 1024 * 1024,
            "swap_free_kib": 7 * 1024 * 1024,
            "psi_some_avg60": 0.5,
            "psi_full_avg60": 0.1,
            "swap_out_mib_per_minute": 0.0,
            "oom_kills": 0,
            "host": host,
        },
        "projects": projects or [],
        "sessions": sessions or [],
    }


class StorageRollupAndPruneTests(unittest.TestCase):
    def test_rollups_match_legacy_attribution_and_session_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            db = OwnerHistoryDB(state)
            now = 1_800_000_000.0
            for idx in range(12):
                ts = now - (12 - idx) * 300
                sev = "warning" if idx in (4, 5) else ("critical" if idx == 6 else "normal")
                reasons = ["Windows 가용 RAM 0.9 GiB"] if sev != "normal" else []
                db.append_resource_sample(
                    _sample_record(
                        ts,
                        severity=sev,
                        reasons=reasons,
                        projects=[
                            {"project": "alpha", "rss_kib": (idx + 1) * 102400},
                            {"project": "beta", "rss_kib": 51200},
                        ],
                        sessions=[
                            {
                                "provider": "codex",
                                "root_pid": 1001,
                                "root_name": "codex",
                                "project": "alpha",
                                "age_seconds": 7200.0 - (12 - idx) * 300.0,
                                "rss_kib": (idx + 1) * 102400,
                                "mcp_count": 2 if idx >= 5 else 1,
                            },
                            {
                                "provider": "pi",
                                "root_pid": 2002,
                                "root_name": "omp",
                                "project": "beta",
                                "age_seconds": 3600.0 - (12 - idx) * 300.0,
                                "rss_kib": 51200,
                                "mcp_count": 0,
                            },
                        ],
                    ),
                    retention_days=14,
                )

            # Query via v0.5 rollups.
            attr_fast = memory_attribution(state, now - 3 * 3600, 300)
            sess_fast = session_history(state, now - 86400, now=now, limit=10)
            episodes = alert_episodes(
                iter_history(state, now - 86400, fields=("timestamp", "severity", "reasons"))
            )
            self.assertEqual(len(episodes), 1)
            self.assertEqual(episodes[0]["worst_severity"], "critical")

            # Drop rollups_v050 marker and rollup tables to simulate pre-v0.5 DB & verify backfill.
            conn = _open_db(db.path)
            try:
                conn.execute("DELETE FROM meta WHERE key = 'rollups_v050'")
                conn.execute("DELETE FROM bucket_5m_meta")
                conn.execute("DELETE FROM project_bucket_5m")
                conn.execute("DELETE FROM session_rollup")
                conn.commit()
            finally:
                conn.close()

            attr_legacy = memory_attribution(state, now - 3 * 3600, 300)
            sess_legacy = session_history(state, now - 86400, now=now, limit=10)
            self.assertEqual(attr_fast, attr_legacy)
            self.assertEqual(sess_fast, sess_legacy)
            self.assertEqual(len(session_history(state, now - 86400, now=now, limit=1)), 1)

            # Fresh process open triggers one-time backfill cleanly.
            OwnerHistoryDB._ready_paths.clear()
            db.append_resource_sample(_sample_record(now, severity="normal"), retention_days=14)
            conn = _open_db(db.path, readonly=True)
            try:
                marker = conn.execute("SELECT value FROM meta WHERE key = 'rollups_v050'").fetchone()
                self.assertIsNotNone(marker)
            finally:
                conn.close()
            # The new sample explicitly reports no sessions. Preserve that
            # zero-usage observation independently of the backfilled rows.
            expected = dict(attr_legacy, rows=[*attr_legacy['rows'], {'timestamp': now, 'projects': {}}])
            self.assertEqual(memory_attribution(state, now - 3 * 3600, 300), expected)
            self.assertEqual(session_history(state, now - 86400, now=now, limit=10), sess_legacy)

    def test_prune_storage_guards_unimported_and_vacuums_on_confirm(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            legacy_hist = state / "history-2026-12-01.jsonl"
            legacy_disk = state / "disk-history-2026-12-01.jsonl"
            keep_file = state / "state.json"
            legacy_hist.write_text('{"timestamp": 1}\n' * 100, encoding="utf-8")
            legacy_disk.write_text('{"timestamp": 1}\n' * 50, encoding="utf-8")
            keep_file.write_text("{}", encoding="utf-8")

            db = OwnerHistoryDB(state)
            db.append_resource_sample(_sample_record(time.time()), retention_days=14)

            # Remove jsonl_imported marker to simulate an unimported DB; prune must refuse to touch legacy JSONL.
            conn = _open_db(db.path)
            try:
                conn.execute("DELETE FROM meta WHERE key = 'jsonl_imported'")
                conn.commit()
            finally:
                conn.close()

            res_blocked = db.prune_storage(dry_run=False, vacuum=False)
            self.assertFalse(res_blocked["jsonl_imported"])
            self.assertEqual(res_blocked["legacy_files"], 0)
            self.assertEqual(res_blocked["removed_files"], 0)
            self.assertTrue(legacy_hist.exists())

            # Mark jsonl_imported and verify dry-run then confirm + VACUUM.
            conn = _open_db(db.path)
            try:
                conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('jsonl_imported', '1')")
                conn.commit()
            finally:
                conn.close()

            res_dry = db.prune_storage(dry_run=True, vacuum=True)
            self.assertTrue(res_dry["jsonl_imported"])
            self.assertEqual(res_dry["legacy_files"], 2)
            self.assertGreater(res_dry["legacy_bytes"], 0)
            self.assertEqual(res_dry["removed_files"], 0)
            self.assertTrue(legacy_hist.exists())

            # Simulate fresh CLI process (empty _ready_paths) so _ensure_ready runs before VACUUM.
            OwnerHistoryDB._ready_paths.clear()
            res_confirm = db.prune_storage(dry_run=False, vacuum=True)
            self.assertEqual(res_confirm["removed_files"], 2)
            self.assertFalse(legacy_hist.exists())
            self.assertFalse(legacy_disk.exists())
            self.assertTrue(keep_file.exists())

            # Auto-vacuum mode should now be INCREMENTAL (2).
            conn = sqlite3.connect(str(db.path))
            try:
                mode = conn.execute("PRAGMA auto_vacuum").fetchone()[0]
                self.assertEqual(mode, 2)
            finally:
                conn.close()

    def test_stabilize_recovery_preserves_memory_diagnosis(self):
        from wsl_resource_guard.daemon import Evaluation, stabilize_recovery
        diag = {"kind": "wsl_cache_starvation", "title": "test", "detail": "detail"}
        ev = Evaluation("normal", [], [], memory_diagnosis=diag)
        held, _, recovered = stabilize_recovery(ev, "warning", ["old"], 1000.0, 990.0, Settings())
        self.assertFalse(recovered)
        self.assertEqual(held.memory_diagnosis, diag)

        ev_pending = Evaluation("normal", [], [], pending_reasons=["waiting"], memory_diagnosis=diag)
        held2, _, recovered2 = stabilize_recovery(ev_pending, "warning", ["old"], 1000.0, 990.0, Settings())
        self.assertFalse(recovered2)
        self.assertEqual(held2.memory_diagnosis, diag)


class ProcessDetectionAndBatchUnitTests(unittest.TestCase):
    def test_detect_pi_and_omp_providers(self):
        def _proc(name: str, command: str) -> ProcessInfo:
            return ProcessInfo(
                pid=42, ppid=1, uid=1000, name=name, state="S",
                rss_kib=1024, swap_kib=0, age_seconds=10.0,
                cwd="/home/user/proj", cgroup="/user.slice", command=command,
            )

        self.assertEqual(detect_provider(_proc("omp", "omp --model sonnet")), "pi")
        self.assertEqual(detect_provider(_proc("pi", "pi chat")), "pi")
        self.assertEqual(
            detect_provider(_proc("node", "node /usr/local/lib/node_modules/@mariozechner/pi-coding-agent/dist/cli.js")),
            "pi",
        )
        # Ensure normal commands containing 'pi' substring are NOT false positives.
        self.assertIsNone(detect_provider(_proc("python3", "python3 pipeline.py")))

    def test_precompiled_mcp_detection_still_matches(self):
        proc = ProcessInfo(
            pid=42, ppid=1, uid=1000, name="node", state="S",
            rss_kib=1024, swap_kib=0, age_seconds=10.0,
            cwd="/home/user/proj", cgroup="/user.slice",
            command="node /opt/servers/mcp-server-filesystem/index.js",
        )
        self.assertTrue(proc.is_mcp)
        self.assertFalse(
            ProcessInfo(
                pid=43, ppid=1, uid=1000, name="wrg", state="S",
                rss_kib=1024, swap_kib=0, age_seconds=10.0,
                cwd="/home/user/proj", cgroup="/user.slice",
                command="wrg mcp --json",
            ).is_mcp
        )

    def test_unit_states_batches_live_systemctl_and_handles_mismatch(self):
        ctrl = Controller.__new__(Controller)
        # Simulate live command path by swapping module-level `command` reference.
        sample_out = (
            "Id=a.service\nActiveState=active\nSubState=running\n\n"
            "Id=b.service\nActiveState=inactive\nSubState=dead\n"
        )
        fake_cmd = Mock(return_value=sample_out)
        with patch("wsl_resource_guard.service_control.command", fake_cmd):
            ctrl.run = fake_cmd
            parsed = ctrl.unit_states(["a.service", "b.service"])
        fake_cmd.assert_called_once()
        self.assertEqual(parsed["a.service"]["ActiveState"], "active")
        self.assertEqual(parsed["b.service"]["ActiveState"], "inactive")

        # Mismatched block count returns empty dict so callers safely fall back per-unit.
        bad_cmd = Mock(return_value="Id=a.service\nActiveState=active\n")
        with patch("wsl_resource_guard.service_control.command", bad_cmd):
            ctrl.run = bad_cmd
            self.assertEqual(ctrl.unit_states(["a.service", "b.service"]), {})


class SimulatorAndCLITests(unittest.TestCase):
    def _populate_flapping_host_ram_db(self, state: Path, now: float) -> None:
        db = OwnerHistoryDB(state)
        # 6 hours of 60s samples: Windows available RAM oscillates 0.9~1.5 GiB while Commit is healthy (62%).
        start = now - 6 * 3600
        for minute in range(360):
            ts = start + minute * 60
            # Flap below 1.0 GiB every 30 minutes for 10 minutes.
            low_host = (minute % 30) < 10
            h_avail = int(0.9 * 2**30) if low_host else int(1.5 * 2**30)
            db.append_resource_sample(
                _sample_record(
                    ts,
                    mem_avail_kib=10 * 1024 * 1024,
                    host_avail_bytes=h_avail,
                    host_commit_used=int(25 * 2**30),
                    host_commit_limit=int(40 * 2**30),  # 62.5% commit
                ),
                retention_days=14,
            )

    def test_simulator_quantifies_v042_vs_v050_email_reduction(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            now = 1_800_000_000.0
            self._populate_flapping_host_ram_db(state, now)

            old_settings = Settings(
                state_dir=str(state),
                gmail_enabled=True,
                alert_routing_warning="",
                alert_routing_critical="",
                email_recovery_notifications=True,
                email_burst_window_seconds=0,
                email_daily_limit=100,
                email_quiet_mode="off",
                email_critical_reminder_seconds=900,
                escalation_cooldown_seconds=900,
                critical_downgrade_sustain_seconds=0,
                host_ram_pressure_commit_percent=0.0,
                host_ram_critical_floor_gib=0.0,
            )
            result = simulate_alert_policy(
                state,
                old_settings,
                {
                    "alert_routing_warning": "push,windows_toast,discord,webhook",
                    "host_ram_pressure_commit_percent": 80.0,
                    "email_recovery_notifications": False,
                    "email_burst_window_seconds": 300,
                    "email_daily_limit": 6,
                },
                days=1,
                now=now,
            )
            self.assertEqual(result["sample_count"], 360)
            self.assertGreater(result["current"]["estimated_emails"], 0)
            self.assertEqual(result["proposed"]["estimated_emails"], 0)
            self.assertEqual(result["reduction_percent"], 100.0)

            # Invalid threshold order raises ValueError.
            with self.assertRaises(ValueError):
                simulate_alert_policy(state, old_settings, {"warning_available_gib": 0.5, "critical_available_gib": 2.0})

    def test_cli_alerts_simulate_and_storage_prune(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            state.mkdir()
            cfg = Path(tmp) / "config.toml"
            cfg.write_text(f'state_dir = "{state}"\ngmail_enabled = true\n', encoding="utf-8")
            now = time.time()
            self._populate_flapping_host_ram_db(state, now)

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli.main(["--config", str(cfg), "alerts", "simulate", "--days", "1",
                               "--set", "email_daily_limit=4", "--json"])
            self.assertEqual(rc, 0)
            sim_data = json.loads(buf.getvalue())
            self.assertEqual(sim_data["applied_changes"]["email_daily_limit"], 4)
            self.assertEqual(sim_data["sample_count"], 360)

            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = cli.main(["--config", str(cfg), "storage", "prune", "--json"])
            self.assertEqual(rc2, 0)
            prune_data = json.loads(buf2.getvalue())
            self.assertTrue(prune_data["dry_run"])

    @unittest.skipIf(create_app is None, "starlette not installed")
    def test_web_simulate_endpoint_validates_and_forwards(self):
        control = Mock(return_value={"days": 14, "sample_count": 100, "current": {}, "proposed": {}})
        origin = "https://pc.example.ts.net:9443"
        app = create_app(
            {"origin": origin, "allowed_logins": ["owner@example.com"], "secret_key": "test-secret"},
            control,
        )
        client = TestClient(_UnixTransportASGI(app), base_url=origin)
        headers = {"Tailscale-User-Login": "owner@example.com"}
        csrf = client.get("/api/bootstrap", headers=headers).json()["csrf"]
        post_headers = {**headers, "Origin": origin, "X-CSRF-Token": csrf}

        resp = client.post("/api/settings/simulate", headers=post_headers,
                           json={"changes": {"email_daily_limit": 5}, "days": 7})
        self.assertEqual(resp.status_code, 200)
        control.assert_called_once_with({"op": "simulate", "changes": {"email_daily_limit": 5}, "days": 7})

        bad = client.post("/api/settings/simulate", headers=post_headers, json={"days": 999})
        self.assertEqual(bad.status_code, 400)


if __name__ == "__main__":
    unittest.main()
