"""Heartbeat slots follow elapsed scheduled time, including DST and restarts."""
from datetime import datetime
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from wsl_resource_guard import daemon
from wsl_resource_guard.config import Settings
from wsl_resource_guard.notifications import NotificationResult
from test_daemon import metrics,snapshot


def setUpModule() -> None:
    # Never queue a toast or write a fixture heartbeat to an installed Windows agent.
    unittest.enterModuleContext(patch("wsl_resource_guard.hostbridge.windows_agent_dir", return_value=None))
    unittest.enterModuleContext(patch("wsl_resource_guard.hostbridge.powershell_path", return_value=None))
    unittest.enterModuleContext(patch("wsl_resource_guard.gpu.nvidia_smi_path", return_value=None))


class HeartbeatSlotTests(unittest.TestCase):
    def test_cli_distinguishes_failed_attempt_from_success(self):
        import io
        from contextlib import redirect_stdout
        from types import SimpleNamespace
        from wsl_resource_guard import cli
        with tempfile.TemporaryDirectory() as directory:
            settings=Settings(state_dir=directory,disk_drives=[])
            daemon.save_state(settings.state_path/'state.json',{'last_email_status':100})
            out=io.StringIO()
            with (patch.object(cli,'_load_settings',return_value=settings),
                  patch.object(cli,'sample',return_value=(metrics(12),snapshot(),daemon.Evaluation('normal',[],[]))),
                  patch.object(cli,'Notifier') as notifier,redirect_stdout(out)):
                notifier.return_value.channel_status.return_value={}
                cli.cmd_status(SimpleNamespace(config=None))
            self.assertIn('last email attempt',out.getvalue())
            self.assertIn('last email sent    확인된 성공 기록 없음',out.getvalue())

    def test_future_slot_warns_in_observations(self):
        with tempfile.TemporaryDirectory() as directory:
            settings=Settings(state_dir=directory,disk_drives=[],email_heartbeat_enabled=True)
            now=datetime(2026,10,6,1,1).timestamp()
            daemon.save_state(settings.state_path/'state.json',{'last_email_hour_slot':f'epoch:{int(now+86400)}'})
            with (patch.object(daemon,'read_system_metrics',return_value=metrics(12,timestamp=now)),
                  patch.object(daemon,'read_disks',return_value=[]),
                  patch.object(daemon, 'read_host_snapshot', return_value={}),
                  patch.object(daemon,'build_snapshot',return_value=snapshot())):
                _,_,evaluation=daemon.sample(settings)
            self.assertTrue(any('미래 heartbeat' in text for text in evaluation.observations))

    def test_all_supported_sampling_cadences_catch_each_due_hour_once(self):
        settings=Settings(email_heartbeat_enabled=True,email_heartbeat_minute=0)
        base=datetime(2026,10,6).timestamp()+60
        for step in (5,15,60,120,600):
            last=''; sent=[]
            for now in range(int(base),int(base)+86400-60,step):
                if daemon.email_heartbeat_due(now,last,settings):
                    sent.append(now)
                    last=daemon.email_heartbeat_slot(now,settings)
            with self.subTest(step=step): self.assertEqual(len(sent),24)

    def test_legacy_future_and_latest_processed_slots(self):
        settings=Settings(email_heartbeat_enabled=True,email_heartbeat_minute=20)
        now=datetime(2026,10,6,12,23).timestamp()
        self.assertTrue(daemon.email_heartbeat_due(now,'2026-10-06T10',settings))
        self.assertFalse(daemon.email_heartbeat_due(now,'2026-10-06T12',settings))
        latest=daemon.email_heartbeat_slot(now,settings)
        self.assertFalse(daemon.email_heartbeat_due(now+15,latest,settings))
        self.assertTrue(daemon.email_heartbeat_due(now,'epoch:'+str(int(now+86400)),settings))
        self.assertTrue(daemon.email_heartbeat_due(now,'broken',settings))
        self.assertLessEqual(daemon.next_email_heartbeat_at(now,'',settings).timestamp(),now)
        self.assertGreater(daemon.next_email_heartbeat_at(now,latest,settings).timestamp(),now)

    def test_dst_fold_and_non_hour_offset_use_distinct_epochs(self):
        original=os.environ.get('TZ')
        try:
            for zone,month,day,minute,difference in (
                    ('America/New_York',11,1,10,3600),('Australia/Lord_Howe',4,5,45,1800)):
                os.environ['TZ']=zone; time.tzset()
                settings=Settings(email_heartbeat_enabled=True,email_heartbeat_minute=minute)
                first=datetime(2026,month,day,1,minute,tzinfo=ZoneInfo(zone),fold=0).timestamp()
                second=datetime(2026,month,day,1,minute,tzinfo=ZoneInfo(zone),fold=1).timestamp()
                with self.subTest(zone=zone):
                    self.assertEqual(second-first,difference)
                    old=daemon.email_heartbeat_slot(first,settings)
                    self.assertTrue(daemon.email_heartbeat_due(second,old,settings))
                    self.assertNotEqual(old,daemon.email_heartbeat_slot(second,settings))
                    self.assertEqual(daemon.next_email_heartbeat_at(first,old,settings).timestamp(),second)
            os.environ['TZ']='America/New_York'; time.tzset()
            settings=Settings(email_heartbeat_enabled=True,email_heartbeat_minute=30)
            first=datetime(2026,3,8,1,30,tzinfo=ZoneInfo('America/New_York')).timestamp()
            following=daemon.next_email_heartbeat_at(first,daemon.email_heartbeat_slot(first,settings),settings)
            self.assertEqual(following.hour,3)
            self.assertEqual(following.timestamp()-first,3600)
        finally:
            if original is None: os.environ.pop('TZ',None)
            else: os.environ['TZ']=original
            time.tzset()
