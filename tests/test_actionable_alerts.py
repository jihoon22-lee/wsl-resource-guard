import copy
from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from wsl_resource_guard.actions import Actions
from wsl_resource_guard.config import Settings
from wsl_resource_guard.delivery import Delivery
from wsl_resource_guard.identity import describe_target, process_identity
from wsl_resource_guard.incidents import RECURRENCE_MERGE_SECONDS, atomic_write, read_store, reconcile, incident_message
from wsl_resource_guard.metrics import SystemMetrics
from wsl_resource_guard.notifications import NotificationResult
from wsl_resource_guard.processes import ProcessInfo, ProcessSnapshot, SessionUsage, ProjectUsage, is_stale_session, _persistent_provider


def setUpModule() -> None:
    # Never queue a toast or write a fixture heartbeat to an installed Windows agent.
    unittest.enterModuleContext(patch("wsl_resource_guard.hostbridge.windows_agent_dir", return_value=None))
    unittest.enterModuleContext(patch("wsl_resource_guard.hostbridge.powershell_path", return_value=None))
    unittest.enterModuleContext(patch("wsl_resource_guard.gpu.nvidia_smi_path", return_value=None))


def fixture(shared=False):
    p = ProcessInfo(100, 1, os.getuid(), 'codex', 'S', 500, 0, 200000, '/work/demo', '/init.scope',
                    '/usr/bin/codex app-server' if shared else '/usr/bin/codex', start_ticks=10)
    child = replace(p, pid=101, ppid=100, name='node', command='node tool', start_ticks=11)
    usage = SessionUsage(100, 'codex', 'codex', 'demo', 200000, youngest_process_age_seconds=200000,
                         rss_kib=1000, process_count=2, mcp_rss_kib=500, persistent=shared,
                         projects=[ProjectUsage(100,'codex','demo',rss_kib=1000,process_count=2)])
    return ProcessSnapshot({100:p,101:child},[usage],[],{100:100,101:100},{100:'codex'})


def metrics(now=1000, available=8):
    return SystemMetrics(timestamp=now,mem_total_kib=16*1048576,mem_available_kib=available*1048576,
                         swap_total_kib=0,swap_free_kib=0,psi_some_avg60=0,psi_full_avg60=0,pswpout_pages=0,oom_kills=0)


def condition(key='warning.mcp_total',severity='warning'):
    return {'key':key,'severity':severity,'reason':'MCP memory threshold exceeded'}


DISK = {'key': 'warning.disk.E:', 'severity': 'warning', 'reason': 'E: 디스크 여유 15.0%'}


def disk_metrics(now, percent=15.0, status='ok'):
    value = metrics(now)
    value.disks = [{'id': 'E:', 'kind': 'windows', 'status': status, 'total_bytes': 1000,
                    'available_bytes': percent * 10, 'available_percent': percent, 'error': ''}]
    return value


class IdentityTests(unittest.TestCase):
    def test_shared_runtime_is_not_an_idle_conversation_or_kill_candidate(self):
        snap=fixture(True)
        row=describe_target(snap,100)
        self.assertEqual(row['kind'],'shared_runtime')
        self.assertFalse(row['killable'])
        self.assertFalse(is_stale_session(snap.sessions[0],48))
        self.assertTrue(row['kill_block_reason'])

    def test_program_argument_cannot_impersonate_a_persistent_server(self):
        self.assertIsNone(_persistent_provider('codex','/usr/bin/codex exec echo app-server'))
        self.assertIsNone(_persistent_provider('bash','echo codex app-server'))
        self.assertEqual(_persistent_provider('codex', '/path with spaces/codex app-server',
                          ('/path with spaces/codex', 'app-server')), 'codex')
        self.assertEqual(_persistent_provider('codex', '', ('/path/codex','-c','setting=value','app-server')), 'codex')
        self.assertIsNone(_persistent_provider('codex', '', ('codex','-c','app-server','exec','echo')))

    def test_identity_changes_on_pid_reuse_or_reboot(self):
        p=fixture().processes[100]
        self.assertNotEqual(process_identity(p,'boot-a'),process_identity(replace(p,start_ticks=20),'boot-a'))
        self.assertNotEqual(process_identity(p,'boot-a'),process_identity(p,'boot-b'))

    def test_matching_explicit_id_is_required_for_a_task_title(self):
        snap=fixture()
        metadata={'101':{'start_ticks':11,'thread_id':'thread-a','title':'Task A','source':'explicit_environment'}}
        self.assertEqual(describe_target(snap,100,metadata)['tasks'][0]['title'],'Task A')
        metadata['101']['start_ticks']=12
        self.assertEqual(describe_target(snap,100,metadata)['task_identity'],'unavailable')

    def test_multiple_task_ids_prevent_whole_tree_termination(self):
        snap=fixture()
        metadata={str(pid):{'start_ticks':p.start_ticks,'thread_id':str(pid),'title':'same project'} for pid,p in snap.processes.items()}
        self.assertFalse(describe_target(snap,100,metadata)['killable'])


class IncidentTests(unittest.TestCase):
    def setUp(self):
        self.settings=Settings(recovery_sustain_seconds=30)
        self.snap=fixture(True)

    def update(self,previous,conditions,now,**kwargs):
        return reconcile(previous,conditions,self.snap,metrics(now),self.settings,boot=kwargs.get('boot','boot-a'))

    def test_different_conditions_same_severity_have_separate_stable_ids(self):
        one=self.update({},[condition()],1000)
        two=self.update(one,[condition(),condition('warning.session.100')],1015)
        self.assertEqual(len(two['incidents']),2)
        self.assertIn(one['incidents'][0]['id'],[r['id'] for r in two['incidents']])
        self.assertEqual(len({r['id'] for r in two['incidents']}),2)

    def test_partial_recovery_retains_other_incidents(self):
        start=self.update({},[condition(),condition('warning.session.100')],1000)
        first=self.update(start,[condition()],1015)
        final=self.update(first,[condition()],1045)
        bykey={r['key'].split(':')[0]:r['state'] for r in final['incidents']}
        self.assertEqual(bykey['mcp_total'],'active')
        self.assertEqual(bykey['session'],'resolved')

    def test_collection_gap_does_not_mean_recovered(self):
        before=self.update({},[condition()],1000)
        after=self.update(before,[],2000)
        self.assertEqual(after['incidents'][0]['state'],'unknown')

    def test_unobserved_psi_does_not_recover(self):
        before=self.update({},[condition('warning.psi_some')],1000)
        m=replace(metrics(1015),psi_some_avg60=None)
        after=reconcile(before,[],self.snap,m,self.settings,boot='boot-a')
        self.assertEqual(after['incidents'][0]['state'],'unknown')

    def test_mcp_volume_and_memory_pressure_are_different(self):
        row=self.update({},[condition()],1000)['incidents'][0]
        self.assertEqual(row['priority'],'review')
        pressured=reconcile({},[condition()],self.snap,metrics(1000,1),self.settings,boot='boot-a')['incidents'][0]
        self.assertEqual(pressured['priority'],'pressure')

    def resolved(self):
        first=self.update({},[condition()],1000)
        done=self.update(self.update(first,[],1015),[],1045)
        row=done['incidents'][0]
        self.assertEqual((row['state'],row['revision'],row['recovery_pending']),('resolved',1,True))
        return first,done

    def observe_until(self, store, end):
        while store['updated_at'] < end:
            store = self.update(store, [], min(end, store['updated_at'] + 15))
        return store

    def test_recovery_confirmation_requires_observations_for_each_resource(self):
        for kind, key in (('psi', 'warning.psi_some'), ('psi_full', 'critical.psi_full'),
                          ('disk', 'warning.disk.C:')):
            with self.subTest(kind=kind):
                def reading(now, available=True):
                    value = metrics(now)
                    if kind == 'psi' and not available:
                        value.psi_some_avg60 = value.psi_full_avg60 = None
                    if kind == 'psi_full' and not available:
                        value.psi_full_avg60 = None
                    if kind == 'disk':
                        value.disks = [{'id': 'C:', 'status': 'ok' if available else 'error'}]
                    return value
                def update(store, conditions, now, available=True):
                    return reconcile(store, conditions, self.snap, reading(now, available),
                                     self.settings, boot='boot-a')
                store = update({}, [condition(key, 'critical' if key.startswith('critical') else 'warning')], 1000)
                store = update(update(store, [], 1015), [], 1045)
                for now in range(1060, 2846, 15):
                    store = update(store, [], now, False)
                row = store['incidents'][0]
                self.assertEqual(row['revision'], 1)
                self.assertTrue(row['recovery_pending'])
                self.assertTrue(row['recovery_paused'])
                for now in range(2860, 4661, 15):
                    store = update(store, [], now)
                row = store['incidents'][0]
                self.assertEqual(row['revision'], 2)
                self.assertEqual(row['recovery_confirmed_at'], 4660)
                self.assertEqual(update(store, [], 4675)['incidents'][0]['revision'], 2)

    def test_gap_and_legacy_pending_record_restart_the_confirmation_window(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                _, store = self.resolved()
                if legacy:
                    for key in ('recovery_since', 'recovery_checked_at'):
                        store['incidents'][0].pop(key, None)
                store = self.update(store, [], 3000)
                self.assertEqual(store['incidents'][0]['revision'], 1)
                store = self.observe_until(store, 4800)
                self.assertEqual(store['incidents'][0]['recovery_confirmed_at'], 4800)

    def test_pending_recurrence_cannot_confirm_recovery_or_split_an_unconfirmed_incident(self):
        first, store = self.resolved()
        store = self.observe_until(store, 2830)
        store = reconcile(store, [], self.snap, metrics(2845), self.settings, boot='boot-a',
                          pending=[{'key': 'warning.mcp_total'}])
        self.assertEqual(store['incidents'][0]['revision'], 1)
        again = self.update(store, [condition()], 2860)
        self.assertEqual(len(again['incidents']), 1)
        self.assertEqual(again['incidents'][0]['id'], first['incidents'][0]['id'])
        self.assertEqual(again['incidents'][0]['revision'], 1)

    def test_recurrence_uses_a_new_id_after_confirmed_recovery(self):
        first,done=self.resolved()
        confirmed=self.observe_until(done,1045+RECURRENCE_MERGE_SECONDS)
        again=self.update(confirmed,[condition()],1060+RECURRENCE_MERGE_SECONDS)
        active=next(r for r in again['incidents'] if r['state']=='active')
        self.assertNotEqual(first['incidents'][0]['id'],active['id'])

    def test_recurrence_within_window_continues_the_same_incident(self):
        first,done=self.resolved()
        again=self.update(done,[condition()],1060)
        self.assertEqual(len(again['incidents']),1)
        row=again['incidents'][0]
        self.assertEqual((row['id'],row['state'],row['revision'],row['recurrences']),(first['incidents'][0]['id'],'active',1,1))
        self.assertNotIn('resolved_at',row)
        self.assertTrue(row['transitions'][-1]['recurred'])
        # Resolving again restarts the quiet window from the new resolution.
        later=self.update(self.update(again,[],1075),[],1105)
        self.assertEqual((later['incidents'][0]['state'],later['incidents'][0]['revision']),('resolved',1))

    def test_recovery_revision_only_after_a_quiet_window(self):
        _,done=self.resolved()
        observed=self.observe_until(done,1045+RECURRENCE_MERGE_SECONDS-1)
        waiting=observed['incidents'][0]
        self.assertEqual((waiting['revision'],waiting['recovery_pending']),(1,True))
        confirmed=self.update(observed,[],1045+RECURRENCE_MERGE_SECONDS)['incidents'][0]
        self.assertEqual(confirmed['revision'],2)
        self.assertNotIn('recovery_pending',confirmed)
        self.assertEqual(confirmed['recovery_confirmed_at'],1045+RECURRENCE_MERGE_SECONDS)

    def test_escalation_on_recurrence_is_a_new_revision(self):
        first,done=self.resolved()
        again=self.update(done,[condition('critical.mcp_total','critical')],1060)['incidents'][0]
        self.assertEqual((again['id'],again['severity'],again['revision']),(first['incidents'][0]['id'],'critical',2))

    def test_downgrade_keeps_revision_but_records_the_new_severity(self):
        first = self.update({}, [condition('critical.available_ram', 'critical')], 1000)
        down = self.update(first, [condition('warning.available_ram')], 1015)
        row = down['incidents'][0]
        self.assertEqual((row['severity'], row['revision']), ('warning', 1))
        self.assertEqual(row['transitions'][-1]['severity'], 'warning')
        # N10/v0.5: flapping back to critical within escalation_cooldown_seconds keeps revision.
        flap = self.update(down, [condition('critical.available_ram', 'critical')], 1030)
        self.assertEqual((flap['incidents'][0]['severity'], flap['incidents'][0]['revision']), ('critical', 1))
        # After escalation_cooldown_seconds, re-escalation bumps revision.
        cooldown = max(self.settings.critical_reminder_seconds, self.settings.escalation_cooldown_seconds)
        down_later = self.update(flap, [condition('warning.available_ram')], 1000 + cooldown)
        up = self.update(down_later, [condition('critical.available_ram', 'critical')], 1015 + cooldown)
        self.assertEqual(up['incidents'][0]['revision'], 2)

    def test_lower_severity_recurrence_preserves_the_original_revision(self):
        first = self.update({}, [condition('critical.available_ram', 'critical')], 1000)
        done = self.update(self.update(first, [], 1015), [], 1045)
        again = self.update(done, [condition('warning.available_ram')], 1060)['incidents'][0]
        self.assertEqual((again['id'], again['revision']), (first['incidents'][0]['id'], 1))

    def test_legacy_resolved_record_is_neither_reannounced_nor_reopened(self):
        first,_=self.resolved()
        legacy=copy.deepcopy(first);legacy['incidents'][0].update(state='resolved',resolved_at=1045,revision=2)
        after=self.update(legacy,[],1100)
        self.assertEqual(after['incidents'][0]['revision'],2)
        again=self.update(after,[condition()],1115)
        self.assertEqual(len(again['incidents']),2)
        self.assertNotEqual(again['incidents'][0]['id'],again['incidents'][1]['id'])

    def test_backward_clock_requires_a_new_observed_window(self):
        _,done=self.resolved()
        restarted=self.update(done,[],1040)
        self.assertEqual(restarted['incidents'][0]['revision'],1)
        confirmed=self.observe_until(restarted,1040+RECURRENCE_MERGE_SECONDS)
        self.assertEqual(confirmed['incidents'][0]['revision'],2)

    def test_link_has_incident_identity_and_html_is_escaped(self):
        row=self.update({},[condition()],1000)['incidents'][0]
        row['reason']='<script>marker</script>'
        title,text,html=incident_message(row,'https://demo.example:9443')
        self.assertIn('/#incident?id='+row['id'],text)
        self.assertNotIn('<script>',html)
        self.assertIn('공용 실행기',text)
        self.assertNotIn('href=',incident_message(row,'javascript:alert(1)')[2])

    def test_malformed_store_is_not_silently_empty(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'incidents.json';path.write_text('{broken')
            with self.assertRaises(ValueError):read_store(path)

    def test_damaged_rows_are_set_aside_and_readers_use_the_rest(self):
        from wsl_resource_guard.incidents import DamagedStore, UnsupportedStore
        good = reconcile({}, [condition()], fixture(True), metrics(), Settings(), boot='test')['incidents'][0]
        damaged = [{'id': 'b' * 32}, {'id': 'not-hex', 'key': 'x'}, 'text', dict(good, id='c' * 32, revision='two'),
                   dict(good, id='d' * 32, transitions='none'), dict(good, id='e' * 32, state='exploded'),
                   {k: v for k, v in dict(good, id='f' * 32).items() if k != 'reason'},
                   dict(good, id='1' * 32, state='resolved', resolved_at='yesterday'),
                   dict(good, id='2' * 32, normal_since=[1]), dict(good, id='3' * 32, recovery_since='soon'),
                   dict(good, id='4' * 32, recovery_checked_at=True)]
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'incidents.json'
            atomic_write(path, {'version': 1, 'updated_at': 1000, 'incidents': [good, *damaged]})
            store = read_store(path)
            self.assertEqual([r['id'] for r in store['incidents']], [good['id']])
            self.assertEqual(len(store['damaged_rows']), len(damaged))
            for text, error in (('{broken', DamagedStore), ('[]', DamagedStore), ('{"version":1,"incidents":5}', DamagedStore),
                                ('{"version":2,"incidents":[]}', UnsupportedStore)):
                path.write_text(text)
                with self.subTest(text=text), self.assertRaises(error):
                    read_store(path)
            for name, content in (('not text', b'\xff\xfe{"version":1}'), ('too large', b' ' * (4 * 1024 * 1024 + 1)),
                                  ('nested too deep', b'[' * 100_000)):
                path.write_bytes(content)
                with self.subTest(content=name), self.assertRaises(DamagedStore):
                    read_store(path)
            path.unlink()
            path.mkdir()                        # not readable now, but nothing says it is damaged
            with self.assertRaises(OSError) as raised:
                read_store(path)
            self.assertNotIsInstance(raised.exception, DamagedStore)

    def test_a_resolved_row_with_a_bad_time_does_not_stop_reconcile(self):
        good = reconcile({}, [condition()], fixture(True), metrics(), Settings(), boot='test')['incidents'][0]
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'incidents.json'
            atomic_write(path, {'version': 1, 'updated_at': 1000, 'incidents': [
                good, dict(good, id='1' * 32, key='other', state='resolved', resolved_at='yesterday')]})
            store = read_store(path)
            after = reconcile(store, [condition()], fixture(True), metrics(1015), Settings(), boot='test')
            self.assertEqual([r['id'] for r in after['incidents']], [good['id']])

    def test_only_the_newest_damage_files_are_kept_even_after_a_clock_rollback(self):
        from wsl_resource_guard.incidents import MAX_DAMAGE_FILES, set_damage_aside
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'incidents.json'
            made = []
            for index in range(MAX_DAMAGE_FILES + 2):
                made.append(set_damage_aside(path, 5000 + index, rows=[index]))
                os.utime(made[-1], (9000 + index, 9000 + index))
            # The clock went back: the newest file now has the smallest name.
            newest = set_damage_aside(path, 100, rows=['newest'])
            kept = set(Path(d).glob('incidents.damaged-*.json'))
            self.assertEqual(len(kept), MAX_DAMAGE_FILES)
            self.assertIn(newest, kept)
            self.assertEqual(kept - {newest}, set(made[-(MAX_DAMAGE_FILES - 1):]))

    def test_guard_keeps_alerting_after_setting_damage_aside(self):
        from wsl_resource_guard import daemon
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            settings = Settings(state_dir=str(root), secrets_path=root / 'secrets.json')
            def run(now, available):
                with (patch.object(daemon, 'build_snapshot', return_value=fixture()),
                      patch.object(daemon, 'read_disks', return_value=[]),
                      patch.object(daemon, 'read_host_snapshot', return_value={}),
                      patch.object(daemon, 'read_system_metrics', return_value=metrics(now, available)),
                      patch('builtins.print') as printed):
                    daemon.sample(settings, incident_mode=True, shared_dir=root)
                return ' '.join(str(call.args[0]) for call in printed.call_args_list)
            run(1000, 1)
            store = read_store(root / 'incidents.json')
            open_row = store['incidents'][0]
            atomic_write(root / 'incidents.json', dict(store, incidents=[open_row, {'id': 'b' * 32, 'key': 'broken'}]))
            log = run(1015, 1)
            after = read_store(root / 'incidents.json')
            self.assertEqual([(r['id'], r['state']) for r in after['incidents']], [(open_row['id'], 'active')])
            self.assertNotIn('damaged_rows', after)
            aside = sorted(root.glob('incidents.damaged-*.json'))
            self.assertEqual(len(aside), 1)
            self.assertEqual(json.loads(aside[0].read_text())['rows'], [{'id': 'b' * 32, 'key': 'broken'}])
            self.assertIn('1 damaged incident row', log)
            # A file that cannot be parsed at all is moved aside whole and alerting restarts.
            (root / 'incidents.json').write_text('{broken')
            log = run(1030, 1)
            self.assertEqual(len(read_store(root / 'incidents.json')['incidents']), 1)
            self.assertEqual(len(sorted(root.glob('incidents.damaged-*.json'))), 2)
            self.assertIn('incident store was unreadable', log)
            # A later version's store is refused and left exactly as it is.
            future = '{"version": 2, "incidents": [], "updated_at": 1}'
            (root / 'incidents.json').write_text(future)
            log = run(1045, 1)
            self.assertEqual((root / 'incidents.json').read_text(), future)
            self.assertIn('incident storage unavailable', log)
            # Old damage files do not accumulate without bound.
            for index in range(12):
                (root / 'incidents.json').write_text('{broken')
                run(1100 + index * 15, 1)
            self.assertLessEqual(len(list(root.glob('incidents.damaged-*.json'))), 5)

    def test_disk_incident_continues_across_reboot(self):
        one = reconcile({}, [DISK], self.snap, disk_metrics(1000), self.settings, boot='boot-a')
        two = reconcile(one, [DISK], self.snap, disk_metrics(5000), self.settings, boot='boot-b')
        self.assertEqual([(r['id'], r['key'], r['state'], r['revision']) for r in two['incidents']],
                         [(one['incidents'][0]['id'], 'disk.E::host', 'active', 1)])

    def test_memory_incident_stays_boot_scoped(self):
        one = self.update({}, [condition()], 1000, boot='boot-a')
        two = self.update(one, [condition()], 5000, boot='boot-b')
        self.assertEqual({r['key'] for r in two['incidents']}, {'mcp_total:boot-a', 'mcp_total:boot-b'})

    def test_legacy_disk_rows_migrate_without_false_recovery(self):
        def legacy(char, key, state, **extra):
            return {'id': char * 32, 'key': key, 'state': state, 'severity': 'warning', 'revision': 1,
                    'opened_at': 900, 'observed_at': 990, 'reason': 'E:', 'transitions': [], **extra}
        out = {'version': 1, 'updated_at': 990, 'incidents': [
            legacy('a', 'disk.E::boot-a', 'active', opened_at=500),
            legacy('b', 'disk.E::boot-0', 'resolved', resolved_at=950, recovery_pending=True,
                   recovery_since=950, recovery_checked_at=990),
            legacy('c', 'disk.E::boot-b', 'active')]}
        for now in range(1000, 1000 + RECURRENCE_MERGE_SECONDS + 60, 15):
            out = reconcile(out, [DISK], self.snap, disk_metrics(now), self.settings, boot='boot-b')
        rows = {r['id'][0]: r for r in out['incidents']}
        self.assertEqual({r['key'] for r in rows.values()}, {'disk.E::host'})
        self.assertEqual({k: (r['state'], r['revision']) for k, r in rows.items()},
                         {'b': ('resolved', 1), 'c': ('active', 1)})
        self.assertEqual(rows['c']['opened_at'], 500)  # The duplicate's history continues in the survivor.
        self.assertTrue(rows['b']['recovery_unconfirmed'])
        self.assertFalse(any('recovery_pending' in r or 'recovery_confirmed_at' in r for r in rows.values()))

    def test_rollback_then_redeploy_keeps_one_open_disk_row(self):
        base = {'severity': 'warning', 'revision': 1, 'opened_at': 900, 'reason': 'E:', 'transitions': []}
        legacy = dict(base, id='2' * 32, key='disk.E::boot-b', state='active', observed_at=990)
        for label, host in (
                ('pending', dict(base, id='1' * 32, key='disk.E::host', state='resolved', observed_at=950,
                                 resolved_at=950, recovery_pending=True, recovery_since=950, recovery_checked_at=990)),
                ('resolving', dict(base, id='1' * 32, key='disk.E::host', state='resolving', observed_at=990,
                                   normal_since=980))):
            with self.subTest(host=label):
                out = {'version': 1, 'updated_at': 990, 'incidents': [dict(host), dict(legacy)]}
                for now in range(1000, 1000 + RECURRENCE_MERGE_SECONDS + 60, 15):
                    out = reconcile(out, [DISK], self.snap, disk_metrics(now), self.settings, boot='boot-b')
                rows = out['incidents']
                self.assertEqual({r['key'] for r in rows}, {'disk.E::host'})
                self.assertEqual([(r['state'], r['revision']) for r in rows if r['state'] != 'resolved'],
                                 [('active', 1)])
                self.assertFalse(any('recovery_confirmed_at' in r or r['revision'] != 1 for r in rows))

    def test_same_boot_legacy_row_keeps_pending_recovery_and_blank_boot_migrates(self):
        base = {'severity': 'warning', 'revision': 1, 'opened_at': 900, 'reason': 'E:', 'transitions': []}
        pending = dict(base, id='d' * 32, key='disk.E::boot-b', state='resolved', observed_at=950, resolved_at=950,
                       recovery_pending=True, recovery_since=950, recovery_checked_at=990)
        out = reconcile({'version': 1, 'updated_at': 990, 'incidents': [pending]}, [], self.snap,
                        disk_metrics(1000, 50.0), self.settings, boot='boot-b')
        self.assertEqual((out['incidents'][0]['key'], out['incidents'][0].get('recovery_pending')),
                         ('disk.E::host', True))
        active = dict(base, id='e' * 32, key='disk.E::', state='active', observed_at=990)
        out = reconcile({'version': 1, 'updated_at': 990, 'incidents': [active]}, [DISK], self.snap,
                        disk_metrics(1000), self.settings, boot='')
        self.assertEqual([(r['id'], r['key'], r['state'], r['revision']) for r in out['incidents']],
                         [('e' * 32, 'disk.E::host', 'active', 1)])

    def test_disk_incident_names_the_wsl_virtual_disk_that_fills_the_drive(self):
        gib = 2 ** 30
        def disks(file_gib=839, wsl_used_gib=299, host='E:'):
            return [{'id': 'E:', 'kind': 'windows', 'status': 'ok', 'total_bytes': 931 * gib, 'used_bytes': 844 * gib,
                     'available_bytes': 87 * gib, 'available_percent': 9.3, 'error': ''},
                    {'id': 'wsl', 'kind': 'wsl', 'status': 'ok', 'used_bytes': wsl_used_gib * gib,
                     'vhd': {'file_bytes': file_gib * gib if file_gib else None, 'host_drive': host,
                             'status': 'ok' if file_gib else 'not-configured'}}]
        def row(**kwargs):
            m = metrics(1000); m.disks = disks(**kwargs)
            return reconcile({}, [DISK], self.snap, m, self.settings, boot='boot-a')['incidents'][0]
        full = row()
        self.assertEqual(full['evidence']['vhd'], {'file_gib': 839.0, 'share_percent': 99, 'reclaim_gib': 540.0})
        self.assertIn('99%', full['guidance']); self.assertIn('839 GiB', full['guidance'])
        self.assertIn('540 GiB', full['guidance']); self.assertIn('VHDX 정리', full['guidance'])
        self.assertEqual(full['measurement'], {'value': 9.3, 'threshold': 20.0, 'unit': '%',
                                               'label': '디스크 여유 · 기준 미만', 'change_since_open': 0.0})
        # Little to give back: the share is still named, the clean-up hint is not.
        tight = row(file_gib=310)
        self.assertIsNone(tight['evidence']['vhd']['reclaim_gib'])
        self.assertNotIn('정리하면', tight['guidance'])
        # A small or impossible share is not presented as the cause.
        for kwargs in (dict(file_gib=30, wsl_used_gib=20), dict(file_gib=2, wsl_used_gib=1),
                       dict(file_gib=900)):          # larger than everything stored on the drive
            unrelated = row(**kwargs)
            self.assertNotIn('vhd', unrelated['evidence'], kwargs)
            self.assertNotIn('가상 디스크', unrelated['guidance'])
        # Numbers that are not current are not combined into a claim either.
        m = metrics(1000); m.disks = disks(); m.disks[0]['status'] = 'error'
        stale = reconcile({}, [DISK], self.snap, m, self.settings, boot='boot-a')['incidents'][0]
        self.assertNotIn('vhd', stale['evidence'])
        self.assertIn('마지막 확인값', stale['measurement']['label'])
        # A floor that decides the alert is named with the percent limit.
        floored = Settings(recovery_sustain_seconds=30, warning_disk_free_gib=100)
        m = metrics(1000); m.disks = disks()
        self.assertIn('100 GiB 미만일 때만',
                      reconcile({}, [DISK], self.snap, m, floored, boot='boot-a')['incidents'][0]['measurement']['label'])
        # An incident opened before measurements existed does not invent a starting value.
        old = {'version': 1, 'updated_at': 990, 'incidents': [
            {'id': 'a' * 32, 'key': 'disk.E::host', 'state': 'active', 'severity': 'warning', 'revision': 1,
             'opened_at': 500, 'observed_at': 990, 'reason': 'E:', 'transitions': []}]}
        m = metrics(1000); m.disks = disks()
        kept = reconcile(old, [DISK], self.snap, m, self.settings, boot='boot-a')['incidents'][0]
        self.assertNotIn('initial_value', kept)
        self.assertNotIn('change_since_open', kept['measurement'])
        # The VHDX lives elsewhere or its size is unknown: no claim about this drive.
        for other in (row(host='C:'), row(file_gib=0)):
            self.assertNotIn('vhd', other['evidence'])
            self.assertIn('저장 공간 화면', other['guidance'])
            self.assertNotIn('가상 디스크', other['guidance'])
        title, plain, _ = incident_message(full, 'https://dashboard.example.com')
        self.assertEqual(title, '디스크 여유 부족 · E:')
        self.assertIn('839 GiB', plain)

    def host_metrics(self, now, status='ok', available_gib=1.5, observed=None, memory=None):
        m = metrics(now)
        m.host = {'schema': 1, 'status': status, 'observed_at': now if observed is None else observed,
                  'attempted_at': now,
                  'memory': memory if memory is not None else {
                      'total_bytes': 32 * 2**30, 'available_bytes': int(available_gib * 2**30),
                      'commit_used_bytes': 40 * 2**30, 'commit_limit_bytes': 100 * 2**30},
                  'vmmem': {'working_set_bytes': 16 * 2**30, 'private_bytes': None}}
        return m

    LOW = {'key': 'warning.host_ram', 'severity': 'warning', 'reason': 'Windows 가용 RAM 1.5 GiB'}

    def test_host_incident_survives_reboot_and_is_unknown_while_windows_is_silent(self):
        one = reconcile({}, [self.LOW], self.snap, self.host_metrics(1000), self.settings, boot='boot-a')
        row = one['incidents'][0]
        self.assertEqual((row['key'], row['priority'], row['stale']), ('host_ram:host', 'pressure', False))
        self.assertEqual(row['measurement']['value'], 1.5)
        self.assertEqual(row['measurement']['threshold'], self.settings.warning_host_available_gib)
        self.assertIn('WSL VM', row['guidance']); self.assertIn('16', row['guidance'])
        # Windows is short of memory: no WSL session is offered as the thing to end.
        self.assertEqual(row['targets'], [])
        self.assertEqual(row['evidence']['host'], {'available_gib': 1.5, 'commit_percent': 40.0, 'vmmem_gib': 16.0,
                                                   'observed_at': 1000, 'current': True})
        self.assertEqual(incident_message(row, '')[0], 'Windows 메모리 부족 · 호스트')
        two = reconcile(one, [self.LOW], self.snap, self.host_metrics(5000), self.settings, boot='boot-b')
        self.assertEqual([(r['id'], r['state'], r['revision']) for r in two['incidents']], [(row['id'], 'active', 1)])
        # The condition is gone but Windows cannot be observed: not a recovery.
        out = two
        for now in range(5015, 5015 + RECURRENCE_MERGE_SECONDS + 300, 15):
            out = reconcile(out, [], self.snap, self.host_metrics(now, status='timeout', observed=5000), self.settings,
                            boot='boot-b')
        self.assertEqual([(r['state'], r['revision']) for r in out['incidents']], [('unknown', 1)])
        # Observed again and fine: resolves, then confirms after the quiet window.
        for now in range(out['updated_at'] + 15, out['updated_at'] + RECURRENCE_MERGE_SECONDS + 300, 15):
            out = reconcile(out, [], self.snap, self.host_metrics(now, available_gib=8), self.settings, boot='boot-b')
        self.assertEqual([(r['state'], r['revision']) for r in out['incidents']], [('resolved', 2)])

    def test_host_incident_does_not_recover_when_the_query_succeeds_without_the_value(self):
        both = [self.LOW, {'key': 'warning.host_commit', 'severity': 'warning', 'reason': 'Windows 커밋 93%'}]
        out = reconcile({}, both, self.snap, self.host_metrics(1000), self.settings, boot='boot-a')
        gaps = ({'total_bytes': None, 'available_bytes': None, 'commit_used_bytes': None, 'commit_limit_bytes': None},
                {'total_bytes': 32 * 2**30, 'available_bytes': 8 * 2**30, 'commit_used_bytes': None,
                 'commit_limit_bytes': None})
        for memory, expected in zip(gaps, ({'host_ram:host': 'unknown', 'host_commit:host': 'unknown'},
                                           {'host_commit:host': 'unknown'})):
            with self.subTest(memory=memory):
                run = out
                for now in range(1015, 1015 + RECURRENCE_MERGE_SECONDS + 600, 15):
                    run = reconcile(run, [], self.snap, self.host_metrics(now, memory=memory), self.settings,
                                    boot='boot-a')
                states = {r['key']: (r['state'], r['revision']) for r in run['incidents']}
                for key, state in expected.items():
                    self.assertEqual(states[key], (state, 1))
        # With RAM readable and fine but commit unreadable, only RAM recovers.
        self.assertEqual(states['host_ram:host'], ('resolved', 2))

    def delivery_fixture(self, directory):
        from wsl_resource_guard.delivery import Delivery
        root = Path(directory); shared = root / 'shared'; shared.mkdir()
        settings = Settings(state_dir=str(root), secrets_path=root / 'secrets.json', windows_toast_enabled=False,
                            discord_enabled=False, push_enabled=False, recovery_sustain_seconds=30,
                            alert_routing_warning='', email_recovery_notifications=True,
                            email_burst_window_seconds=0, email_critical_reminder_seconds=900,
                            email_daily_limit=50)
        settings.secrets_path.write_text(json.dumps(
            {'gmail_to': 'one@example.com', 'gmail_user': 'fixture', 'gmail_app_password': 'fixture'}))
        clock, sent = [1000], []
        engine = Delivery(settings, shared, clock=lambda: clock[0])
        def send(destination, row, notifier, origin):
            sent.append((clock[0], row['state'], incident_message(row, '')[1]))
            return NotificationResult('gmail', True, 'fixture')
        def step(store, conditions, now, metric):
            clock[0] = now
            store = reconcile(store, conditions, self.snap, metric, settings, boot='b')
            atomic_write(root / 'incidents.json', store)
            engine.tick(send=send)
            return store
        return settings, sent, step

    def test_unreadable_critical_value_is_reminded_at_the_slow_interval_with_its_age(self):
        critical = dict(self.LOW, key='critical.host_ram', severity='critical')
        with tempfile.TemporaryDirectory() as directory:
            settings, sent, step = self.delivery_fixture(directory)
            store = step({}, [critical], 1000, self.host_metrics(1000, available_gib=0.8))
            now = 1000
            for now in range(1015, 1000 + 8 * 3600, 15):      # Windows cannot be read for eight hours
                stale = self.host_metrics(now, status='timeout', available_gib=0.8, observed=1000)
                store = step(store, [critical], now, stale)
            self.assertTrue(store['incidents'][0]['stale'])
            # Not every 15 minutes (32 reminders), but still once per warning interval (6 h).
            self.assertEqual([at for at, _, _ in sent], [1000, 1000 + settings.reminder_cooldown_seconds])
            self.assertIn('Windows 값 확인 시각', sent[-1][2])
            self.assertIn('조회하지 못했습니다', sent[-1][2])
            # Readable again and still low: reminded at once, then at the critical interval.
            before = len(sent)
            for later in range(now + 15, now + 1900, 15):
                store = step(store, [critical], later, self.host_metrics(later, available_gib=0.8))
            times = [at for at, _, _ in sent[before:]]
            self.assertEqual(times, [now + 15, now + 15 + settings.critical_reminder_seconds,
                                     now + 15 + 2 * settings.critical_reminder_seconds])
            self.assertNotIn('Windows 값 확인 시각', sent[-1][2])

    def test_unplugged_critical_drive_is_reminded_at_the_slow_interval(self):
        critical = dict(DISK, key='critical.disk.E:', severity='critical')
        with tempfile.TemporaryDirectory() as directory:
            settings, sent, step = self.delivery_fixture(directory)
            store = step({}, [critical], 1000, disk_metrics(1000, 5.0))
            self.assertFalse(store['incidents'][0]['stale'])
            for now in range(1015, 1000 + 24 * 3600, 15):
                store = step(store, [critical], now, disk_metrics(now, 5.0, status='unmounted'))
            self.assertTrue(store['incidents'][0]['stale'])
            self.assertEqual(len(sent), 4)                    # first alert, then every 6 h; was 96 at 15 min
            self.assertEqual({state for _, state, _ in sent}, {'active'})

    def test_host_quiet_periods_count_observations_not_re_reads(self):
        slow = Settings(recovery_sustain_seconds=30, host_memory_refresh_seconds=3600)
        out = reconcile({}, [self.LOW], self.snap, self.host_metrics(1000), slow, boot='b')
        seen = {}
        # Sampled every 15 s without a gap; Windows itself is read once an hour (1060, 4660, 8260).
        for now in range(1060, 8260 + 60, 15):
            observed = 1060 + ((now - 1060) // 3600) * 3600
            out = reconcile(out, [], self.snap, self.host_metrics(now, available_gib=8, observed=observed), slow, boot='b')
            row = out['incidents'][0]
            seen.setdefault((row['state'], bool(row.get('recovery_pending')), row['revision']), now)
        # One good reading re-read for an hour stays "resolving"; the second reading resolves it;
        # the recovery is confirmed only by the third, not by half an hour of re-reading.
        self.assertEqual(seen, {('resolving', False, 1): 1060, ('resolved', True, 1): 4660, ('resolved', False, 2): 8260})

    def test_message_survives_an_absurd_timestamp(self):
        row = reconcile({}, [self.LOW], self.snap, self.host_metrics(1000, status='timeout', observed=1000),
                        self.settings, boot='b')['incidents'][0]
        row['evidence']['host']['observed_at'] = 2 ** 62
        row['observed_at'] = 2 ** 62
        text = incident_message(row, '')[1]
        self.assertIn('관측 시각: 확인 불가', text)
        self.assertNotIn('Windows 값 확인 시각', text)

    def test_host_limits_switched_off_close_the_incident_without_a_recovery_claim(self):
        cases = (('both off', dict(warning_host_available_gib=0, critical_host_available_gib=0), self.LOW),
                 # Only the warning level is off: a warning-level incident is no longer judged.
                 ('warning off', dict(warning_host_available_gib=0), self.LOW))
        for name, changes, condition in cases:
            with self.subTest(case=name):
                out = reconcile({}, [condition], self.snap, self.host_metrics(1000), self.settings, boot='boot-a')
                off = Settings(recovery_sustain_seconds=30, **changes)
                for now in range(1015, 1015 + RECURRENCE_MERGE_SECONDS + 300, 15):
                    out = reconcile(out, [], self.snap, self.host_metrics(now), off, boot='boot-a')
                row = out['incidents'][0]
                self.assertEqual((row['state'], row['revision'], row.get('recovery_unconfirmed')),
                                 ('resolved', 1, True))
        # A critical incident continues as a warning when only the critical level is switched off.
        critical = dict(self.LOW, key='critical.host_ram', severity='critical')
        out = reconcile({}, [critical], self.snap, self.host_metrics(1000, available_gib=0.8), self.settings, boot='b')
        only_warning = Settings(recovery_sustain_seconds=30, critical_host_available_gib=0)
        out = reconcile(out, [self.LOW], self.snap, self.host_metrics(1015, available_gib=0.8), only_warning, boot='b')
        self.assertEqual([(r['state'], r['severity'], r['revision']) for r in out['incidents']], [('active', 'warning', 1)])

    def test_incident_of_a_drive_no_longer_monitored_closes_without_a_recovery_claim(self):
        out = reconcile({}, [DISK], self.snap, disk_metrics(1000), self.settings, boot='boot-a')
        other = disk_metrics(1015)
        other.disks = [dict(other.disks[0], id='C:'), {'id': 'wsl', 'kind': 'wsl', 'status': 'ok'}]
        out = reconcile(out, [], self.snap, other, self.settings, boot='boot-a')
        row = out['incidents'][0]
        self.assertEqual((row['state'], row['revision'], row.get('recovery_unconfirmed')), ('resolved', 1, True))
        self.assertNotIn('recovery_pending', row)
        self.assertTrue(row['transitions'][-1]['unmonitored'])
        title, plain, _ = incident_message(row, '')
        self.assertTrue(title.startswith('감시 종료'))
        self.assertNotIn('해소됐습니다', plain)
        # A recovery that was still being confirmed is withdrawn too, not paused forever.
        pending = reconcile({}, [DISK], self.snap, disk_metrics(1000), self.settings, boot='boot-a')
        for now in range(1015, 1100, 15):
            pending = reconcile(pending, [], self.snap, disk_metrics(now, 50.0), self.settings, boot='boot-a')
        self.assertTrue(pending['incidents'][0]['recovery_pending'])
        gone = disk_metrics(1115); gone.disks = [{'id': 'wsl', 'kind': 'wsl', 'status': 'ok'}]
        closed = reconcile(pending, [], self.snap, gone, self.settings, boot='boot-a')['incidents'][0]
        self.assertEqual((closed['state'], closed['revision'], closed.get('recovery_unconfirmed')), ('resolved', 1, True))
        self.assertNotIn('recovery_pending', closed)
        # Settings that were not read cleanly may list fallback drives: nothing closes.
        broken = Settings(recovery_sustain_seconds=30)
        broken.load_warnings.append('disk_drives: 값의 형식 또는 범위가 올바르지 않습니다.')
        out = reconcile({}, [DISK], self.snap, disk_metrics(1000), broken, boot='boot-a')
        self.assertEqual(reconcile(out, [], self.snap, other, broken, boot='boot-a')['incidents'][0]['state'], 'unknown')
        # An empty disk list is a failed collection, not a configuration change.
        out = reconcile({}, [DISK], self.snap, disk_metrics(1000), self.settings, boot='boot-a')
        empty = disk_metrics(1015); empty.disks = []
        self.assertEqual(reconcile(out, [], self.snap, empty, self.settings, boot='boot-a')['incidents'][0]['state'],
                         'unknown')

    def test_unobserved_disk_after_reboot_is_unknown_not_recovered(self):
        out = reconcile({}, [DISK], self.snap, disk_metrics(1000), self.settings, boot='boot-a')
        for now in range(5000, 5000 + RECURRENCE_MERGE_SECONDS + 300, 15):
            out = reconcile(out, [], self.snap, disk_metrics(now, status='unmounted'), self.settings, boot='boot-b')
        self.assertEqual([(r['state'], r['revision']) for r in out['incidents']], [('unknown', 1)])


class ActionTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.actions=Actions(Path(self.temp.name)/'actions.json')
        self.snap=fixture();self.actor='owner@example.com'

    def preview(self):
        return self.actions.preview(self.snap,100,{},self.actor)

    def test_shared_runtime_cannot_be_previewed(self):
        with self.assertRaisesRegex(ValueError,'상시'):
            self.actions.preview(fixture(True),100,{},self.actor)

    def test_same_token_sends_once_even_after_lost_response(self):
        preview=self.preview()
        with patch('wsl_resource_guard.processes.signal_verified_process',return_value=True) as send:
            self.actions.execute(preview['id'],self.snap,{},self.actor,os.getuid())
            self.actions.execute(preview['id'],self.snap,{},self.actor,os.getuid())
        self.assertEqual(send.call_count,2)
        self.assertEqual(self.actions.load()[preview['id']]['status'],'verifying')

    def test_replaced_root_and_changed_scope_send_nothing(self):
        for change in ('reuse','new-child','exec'):
            with self.subTest(change=change):
                p=self.preview();new=copy.deepcopy(self.snap)
                if change=='reuse':new.processes[100].start_ticks=99
                elif change=='exec':new.processes[101].command='node different-task'
                else:new.processes[102]=replace(new.processes[101],pid=102)
                with patch('wsl_resource_guard.processes.signal_verified_process') as send:
                    result=self.actions.execute(p['id'],new,{},self.actor,os.getuid())
                self.assertEqual(result['status'],'rejected');send.assert_not_called()

    def test_actor_binding_and_expiry(self):
        p=self.preview()
        with self.assertRaises(ValueError):self.actions.execute(p['id'],self.snap,{},'other',os.getuid())
        with patch('wsl_resource_guard.actions.time.time',return_value=p['expires_at']+1),patch('wsl_resource_guard.processes.signal_verified_process') as send:
            self.assertEqual(self.actions.execute(p['id'],self.snap,{},self.actor,os.getuid())['status'],'rejected')
            send.assert_not_called()

    def test_partial_signal_failure_is_preserved_and_not_retried(self):
        p=self.preview()
        with patch('wsl_resource_guard.processes.signal_verified_process',side_effect=[True,PermissionError('private')]) as send:
            result=self.actions.execute(p['id'],self.snap,{},self.actor,os.getuid())
            again=self.actions.execute(p['id'],self.snap,{},self.actor,os.getuid())
        self.assertEqual(send.call_count,2);self.assertEqual(result['status'],'partial')
        self.assertEqual(result['signalled'],[101]);self.assertEqual(again['status'],'partial')
        self.assertNotIn('private',json.dumps(result))

    def test_parent_exit_does_not_hide_remaining_child(self):
        p=self.preview()
        with patch('wsl_resource_guard.processes.signal_verified_process',return_value=True):
            self.actions.execute(p['id'],self.snap,{},self.actor,os.getuid())
        new=copy.deepcopy(self.snap);new.processes.pop(100);new.processes[101].ppid=1
        with patch('wsl_resource_guard.processes.process_start_ticks',return_value=None):
            result=self.actions.status(p['id'],new,self.actor)
        self.assertEqual(result['status'],'remaining');self.assertEqual(result['remaining'],[101])

    def test_unobservable_member_does_not_count_as_completed(self):
        p=self.preview()
        with patch('wsl_resource_guard.processes.signal_verified_process',return_value=True):
            self.actions.execute(p['id'],self.snap,{},self.actor,os.getuid())
        new=copy.deepcopy(self.snap);new.processes={}
        with patch('wsl_resource_guard.processes.process_start_ticks',side_effect=lambda pid:self.snap.processes[pid].start_ticks):
            self.assertEqual(self.actions.status(p['id'],new,self.actor)['status'],'unknown')


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.shared=self.root/'shared';self.shared.mkdir()
        self.settings=Settings(state_dir=str(self.root),secrets_path=self.root/'secrets.json',windows_toast_enabled=False,discord_enabled=False,webhook_enabled=False,push_enabled=False,reminder_cooldown_seconds=3600,alert_routing_warning='',email_recovery_notifications=True,email_burst_window_seconds=0,email_critical_reminder_seconds=900,escalation_cooldown_seconds=900,critical_downgrade_sustain_seconds=0,email_daily_limit=50)
        self.settings.secrets_path.write_text(json.dumps({'gmail_to':'one@example.com,two@example.com','gmail_user':'fixture','gmail_app_password':'fixture'}))
        self.now=1000
        self.engine=Delivery(self.settings,self.shared,clock=lambda:self.now)
        self.store=reconcile({},[condition()],fixture(True),metrics(),self.settings,boot='test')
        self.row=self.store['incidents'][0]
        atomic_write(self.root/'incidents.json',self.store)
        self.calls=[]

    def send(self,destination,row,notifier,origin):
        self.calls.append(destination['recipient'])
        return NotificationResult('gmail',destination['recipient'].startswith('one'),'fixture')

    def ledger(self):return json.loads((self.root/'delivery.json').read_text())

    def test_sampler_downgrade_preserves_defer_and_reminder_but_escalation_alerts(self):
        from wsl_resource_guard import daemon
        for deferred in (False, True):
            with self.subTest(deferred=deferred):
                for name in ('delivery.json', 'state.json', 'incidents.json'):
                    (self.root/name).unlink(missing_ok=True)
                (self.shared/'incident-decisions.json').unlink(missing_ok=True)
                sent = []
                def send(destination, row, *args):
                    sent.append((row['severity'], row['revision']))
                    return NotificationResult('gmail', True, 'fixture')
                with (patch.object(daemon, 'build_snapshot', return_value=fixture()),
                      patch.object(daemon, 'read_disks', return_value=[]),
                      patch.object(daemon, 'read_host_snapshot', return_value={})):
                    for now, available in ((1000, 1), (1015, 3), (1030, 3), (1045, 3),
                                           (1000 + self.settings.critical_reminder_seconds + 15, 1)):
                        self.now = now
                        with patch.object(daemon, 'read_system_metrics', return_value=metrics(now, available)):
                            daemon.sample(self.settings, incident_mode=True, shared_dir=self.shared)
                        row = read_store(self.root/'incidents.json')['incidents'][0]
                        self.engine.tick(send=send)
                        if now == 1000:
                            reminder = self.ledger()['events'][row['id']]['next_reminder_at']
                            if deferred:
                                atomic_write(self.shared/'incident-decisions.json', {row['id']: {
                                    'choice': 'defer', 'at': now, 'until': 4600, 'revision': row['revision']}})
                        if now == 1045:
                            self.assertEqual(sent, [('critical', 1)] * 2)
                            self.assertEqual(self.ledger()['events'][row['id']]['next_reminder_at'], reminder)
                    self.assertEqual(sent, [('critical', 1)] * 2 + [('critical', 2)] * 2)

    def test_sampler_to_delivery_waits_for_observed_recovery_after_psi_failure(self):
        from wsl_resource_guard import daemon
        atomic_write(self.root/'incidents.json', {'version': 1, 'updated_at': 0, 'incidents': []})
        sent = []
        def send(destination, row, *args):
            sent.append((row['state'], row['revision']))
            return NotificationResult('gmail', True, 'fixture')
        with (patch.object(daemon, 'build_snapshot', return_value=fixture()),
              patch.object(daemon, 'read_disks', return_value=[]),
              patch.object(daemon, 'read_host_snapshot', return_value={})):
            for now in range(1000, 4781, 15):
                self.now = now
                lost = 1180 <= now <= 2965
                value = replace(metrics(now), psi_some_avg60=None if lost else 50 if now <= 1030 else 0,
                                psi_full_avg60=None if lost else 25 if now <= 1030 else 0,
                                psi_status='error' if lost else 'normal')
                with patch.object(daemon, 'read_system_metrics', return_value=value):
                    daemon.sample(self.settings, incident_mode=True, shared_dir=self.shared)
                self.engine.tick(send=send)
                if now < 4780:
                    self.assertNotIn(('resolved', 2), sent)
        self.assertEqual(sent, [('active', 1)] * 2 + [('resolved', 2)] * 2)

    def test_partial_delivery_preserved_and_only_failed_destination_retries(self):
        self.engine.tick(send=self.send)
        states=[d['status'] for d in self.ledger()['events'][self.row['id']]['destinations'].values()]
        self.assertEqual(sorted(states),['accepted','retry'])
        self.now=1060;self.store['updated_at']=1060;atomic_write(self.root/'incidents.json',self.store)
        self.engine.tick(send=self.send)
        self.assertEqual(self.calls.count('one@example.com'),1)
        self.assertEqual(self.calls.count('two@example.com'),2)

    def test_new_same_severity_incident_is_not_suppressed_by_defer(self):
        self.engine.tick(send=self.send)
        atomic_write(self.shared/'incident-decisions.json',{self.row['id']:{'choice':'defer','until':9000,'revision':self.row['revision']}})
        self.now=1015
        other=reconcile(self.store,[condition(),condition('warning.session.100')],fixture(True),metrics(1015),self.settings,boot='test')
        atomic_write(self.root/'incidents.json',other)
        before=len(self.calls);self.engine.tick(send=self.send)
        self.assertEqual(len(self.calls)-before,2)

    def test_top_session_change_neither_re_alerts_nor_ends_a_defer(self):
        self.engine.tick(send=self.send)
        atomic_write(self.shared/'incident-decisions.json',{self.row['id']:{'choice':'defer','until':9000,'at':1000,'revision':self.row['revision']}})
        changed=fixture(True);changed.sessions=[]
        self.now=1015
        store=reconcile(self.store,[condition()],changed,metrics(1015),self.settings,boot='test')
        row=store['incidents'][0]
        self.assertEqual((row['id'],row['revision'],row['targets']),(self.row['id'],self.row['revision'],[]))
        atomic_write(self.root/'incidents.json',store)
        before=len(self.calls);self.engine.tick(send=self.send)
        self.assertEqual(len(self.calls),before)
        escalated=reconcile(store,[condition('critical.mcp_total','critical')],changed,metrics(1030),self.settings,boot='test')
        self.assertEqual(escalated['incidents'][0]['revision'],self.row['revision']+1)
        self.now=1030;atomic_write(self.root/'incidents.json',escalated)
        self.engine.tick(send=self.send)
        self.assertEqual(len(self.calls),before+2)

    def test_idle_ticks_do_not_rewrite_the_ledger(self):
        from wsl_resource_guard.delivery import LEDGER_STAMP_SECONDS
        self.engine.tick(send=self.send)
        inode=(self.root/'delivery.json').stat().st_ino
        self.now=1010;self.engine.tick(send=self.send)
        self.assertEqual((self.root/'delivery.json').stat().st_ino,inode)
        stamp_at = 1000 + LEDGER_STAMP_SECONDS + 10
        self.now=stamp_at;self.store['updated_at']=stamp_at;atomic_write(self.root/'incidents.json',self.store)
        self.engine.tick(send=self.send)
        self.assertEqual(self.ledger()['updated_at'],stamp_at)

    def test_flapping_condition_sends_one_alert_and_one_delayed_recovery(self):
        self.engine.tick(send=self.send)
        self.assertEqual(len(self.calls),2)
        atomic_write(self.shared/'incident-decisions.json',{self.row['id']:{'choice':'defer','until':9000,'at':1000,'revision':self.row['revision']}})
        store=self.store;snap=fixture(True)
        # Below threshold, resolved, back above twice: the hovering pattern seen in production.
        # Samples every 15 s: 135 s below (resolves after 120 s), one sample above, twice; then below.
        plan=([[]]*10+[[condition()]])*2+[[]]*10
        for step,conditions in enumerate(plan,1):
            now=1000+15*step
            store=reconcile(store,conditions,snap,metrics(now),self.settings,boot='test')
            self.now=now;atomic_write(self.root/'incidents.json',store);self.engine.tick(send=self.send)
        row=store['incidents'][0]
        self.assertEqual((len(store['incidents']),row['id'],row['revision'],row['recurrences']),(1,self.row['id'],1,2))
        self.assertEqual(len(self.calls),2)  # No new alert, no early recovery notice.
        quiet=row['resolved_at']+RECURRENCE_MERGE_SECONDS
        while store['updated_at'] < quiet:
            stamp=min(quiet,store['updated_at']+15)
            store=reconcile(store,[],snap,metrics(stamp),self.settings,boot='test')
        self.now=quiet;atomic_write(self.root/'incidents.json',store);seen=[]
        self.engine.tick(send=lambda destination,row,*rest:(seen.append((row['state'],row['revision'])) or NotificationResult('gmail',True,'accepted')))
        self.assertEqual(seen,[('resolved',2),('resolved',2)])

    def test_ambiguous_timeout_is_not_automatically_retried(self):
        self.engine.tick(send=lambda *args:NotificationResult('gmail',False,'TimeoutError'))
        self.now=1030
        self.engine.tick(send=self.send)
        self.assertEqual(self.calls,[])
        self.assertEqual({d['status'] for d in self.ledger()['events'][self.row['id']]['destinations'].values()},{'unknown'})

    def test_interrupted_send_is_unknown_after_restart(self):
        self.engine.tick(send=self.send)
        ledger=self.ledger()
        for d in ledger['events'][self.row['id']]['destinations'].values():d['status']='sending'
        atomic_write(self.root/'delivery.json',ledger)
        self.calls=[];self.engine.tick(send=self.send)
        self.assertEqual(self.calls,[])
        self.assertEqual({d['status'] for d in self.ledger()['events'][self.row['id']]['destinations'].values()},{'unknown'})

    def test_interrupted_retry_drops_the_previous_reason(self):
        self.engine.tick(send=self.send)
        ledger=self.ledger()
        for d in ledger['events'][self.row['id']]['destinations'].values():d.update(status='sending',reason='HTTP 500')
        atomic_write(self.root/'delivery.json',ledger)
        self.engine.tick(send=self.send)
        self.assertFalse(any('reason' in d for d in self.ledger()['events'][self.row['id']]['destinations'].values()))

    def test_unconfirmed_recovery_is_never_announced(self):
        self.engine.tick(send=self.send)
        alerted=(self.root/'delivery.json').read_text()
        for marker in ('recovery_pending', 'recovery_unconfirmed'):
            with self.subTest(marker=marker):
                (self.root/'delivery.json').write_text(alerted)
                row=dict(self.row,state='resolved',revision=2,resolved_at=1015,observed_at=1015,**{marker:True})
                self.now=1015;atomic_write(self.root/'incidents.json',dict(self.store,updated_at=1015,incidents=[row]))
                self.calls=[];self.engine.tick(send=self.send)
                self.assertEqual(self.calls,[])
        row=dict(self.row,state='resolved',revision=2,resolved_at=1015,observed_at=1015,recovery_confirmed_at=1015)
        atomic_write(self.root/'incidents.json',dict(self.store,updated_at=1015,incidents=[row]))
        self.engine.tick(send=self.send)
        self.assertEqual(len(self.calls),2)

    def test_journal_failure_does_not_lose_the_delivery_result(self):
        def send(destination,row,notifier,origin):
            return NotificationResult('gmail',False,'HTTP 500')
        with patch('builtins.print',side_effect=BrokenPipeError):
            try:
                self.engine.tick(send=send)
            except BrokenPipeError:
                pass
        states=[d['status'] for d in self.ledger()['events'][self.row['id']]['destinations'].values()]
        self.assertIn('retry',states)
        self.assertNotIn('sending',[s for s in states if s!='pending'])

    def test_stale_collection_sends_nothing(self):
        self.now=2000
        self.assertEqual(self.engine.tick(send=self.send),0)
        self.assertEqual(self.calls,[])

    def test_recovery_supersedes_failed_old_alert(self):
        self.engine.tick(send=self.send)
        resolved=self.row.copy();resolved.update(state='resolved',revision=2,resolved_at=1015,observed_at=1015)
        self.store.update(updated_at=1015,incidents=[resolved]);atomic_write(self.root/'incidents.json',self.store)
        self.now=1015;seen=[]
        self.engine.tick(send=lambda destination,row,*rest:(seen.append(row['state']) or NotificationResult('gmail',True,'accepted')))
        self.assertEqual(seen,['resolved','resolved'])


    def test_reboot_neither_resends_a_disk_alert_nor_claims_recovery(self):
        sent, store = [], {}
        def send(destination, row, notifier, origin):
            sent.append((row['state'], row['revision']))
            return NotificationResult('gmail', True, 'fixture')
        for boot, start, seconds in (('boot-a', 1000, 90), ('boot-b', 1200, 2400)):
            for now in range(start, start + seconds, 15):
                self.now = now
                store = reconcile(store, [DISK], fixture(True), disk_metrics(now), self.settings, boot=boot)
                atomic_write(self.root/'incidents.json', store)
                self.engine.tick(send=send)
        self.assertEqual(sent, [('active', 1)] * 2)
        self.assertEqual(len(store['incidents']), 1)

    def test_stalled_toast_does_not_block_other_channels(self):
        import threading
        from wsl_resource_guard import notifications
        from wsl_resource_guard.disks import _PROBES
        from wsl_resource_guard.notifications import Notifier
        self.engine.settings = replace(self.settings, gmail_enabled=False, windows_toast_enabled=True,
                                       webhook_enabled=True)
        release = threading.Event()
        with (patch('wsl_resource_guard.hostbridge.powershell_path') as path,
              patch.object(notifications, 'TOAST_TIMEOUT_SECONDS', .05),
              patch.object(Notifier, '_send_webhook',
                           return_value=NotificationResult('webhook', True, 'HTTP 200')) as webhook):
            path.side_effect = lambda: release.wait(5) and None
            try:
                self.engine.tick()
            finally:
                release.set()
                _PROBES['windows-toast'].join(3)
        self.assertEqual(webhook.call_count, 1)
        states = {d['channel']: d['status'] for d in self.ledger()['events'][self.row['id']]['destinations'].values()}
        self.assertEqual(states, {'windows_toast': 'unknown', 'webhook': 'accepted'})

    def test_failure_reason_is_kept_logged_and_cleared_on_success(self):
        import contextlib, io
        outcome = {'two': 'PowerShell exit 1: 액세스가\n거부되었습니다 ' + 'x' * 300}
        def send(destination, row, notifier, origin):
            detail = outcome.get(destination['recipient'][:3], 'sent')
            return NotificationResult('gmail', detail == 'sent', detail)
        journal = io.StringIO()
        with contextlib.redirect_stdout(journal):
            self.engine.tick(send=send)
        rows = {d['status']: d for d in self.ledger()['events'][self.row['id']]['destinations'].values()}
        self.assertNotIn('reason', rows['accepted'])
        self.assertTrue(rows['retry']['reason'].startswith('PowerShell exit 1: 액세스가 거부되었습니다 x'))
        self.assertEqual(len(rows['retry']['reason']), 200)
        self.assertEqual(rows['retry']['detail'], '전송에 실패했습니다.')
        self.assertEqual(journal.getvalue().count('delivery channel='), 1)
        self.assertIn('delivery channel=gmail status=retry attempt=1 reason=PowerShell exit 1: 액세스가 거부되었습니다',
                      journal.getvalue())
        outcome.clear()
        self.now = 1060; self.store['updated_at'] = 1060; atomic_write(self.root/'incidents.json', self.store)
        self.engine.tick(send=send)
        self.assertFalse(any('reason' in d for d in self.ledger()['events'][self.row['id']]['destinations'].values()))

    def test_exception_text_never_reaches_the_ledger_or_journal(self):
        import contextlib, io
        def send(destination, row, notifier, origin):
            raise RuntimeError('https://hooks.example.test/private-marker')
        journal = io.StringIO()
        with contextlib.redirect_stdout(journal):
            self.engine.tick(send=send)
        reasons = {d['reason'] for d in self.ledger()['events'][self.row['id']]['destinations'].values()}
        self.assertEqual(reasons, {'RuntimeError'})
        self.assertNotIn('private-marker', (self.root/'delivery.json').read_text() + journal.getvalue())


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        import pwd
        from starlette.testclient import TestClient
        from wsl_resource_guard.service_control import Controller,ControlError
        from wsl_resource_guard.services import ServiceError
        from wsl_resource_guard.web_server import _UnixTransportASGI
        from wsl_resource_guard.webapp import create_app
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name);registry=self.path/'registry.json'
        registry.write_text(json.dumps({'owner':pwd.getpwuid(os.getuid()).pw_name,'origin':'https://fixture.example','services':[]}))
        self.controller=Controller(registry,shared=self.path/'shared')
        self.controller._owner_settings=lambda:Settings(state_dir=str(self.path))
        self.controller._owner_read=lambda operation,args=None: {} if operation=='task-metadata' else read_store(self.path/'incidents.json')
        def control(request):
            try:return self.controller.dispatch(request,uid=999,web_uid=999)
            except ControlError as exc:raise ServiceError('fixture controlled error',code=exc.code) from None
        self.app=create_app({'origin':'https://fixture.example','allowed_logins':['owner@example.com'],'secret_key':'fixture'},control=control)
        self.client=TestClient(_UnixTransportASGI(self.app),base_url='https://fixture.example')
        self.headers={'Tailscale-User-Login':'owner@example.com'}
        self.token=self.client.get('/api/bootstrap',headers=self.headers).json()['csrf']
        self.snap=fixture()
        self.patcher=patch('wsl_resource_guard.processes.build_snapshot',return_value=self.snap);self.patcher.start();self.addCleanup(self.patcher.stop)

    def post(self,path,body,token=True):
        headers=dict(self.headers,Origin='https://fixture.example')
        if token:headers['X-CSRF-Token']=self.token
        return self.client.post(path,headers=headers,json=body)

    def get(self,path):
        return self.client.get(path,headers=self.headers)

    def test_legacy_web_kills_are_removed_and_controller_still_blocks_web_uid(self):
        from wsl_resource_guard.service_control import ControlError
        with patch('wsl_resource_guard.processes.signal_verified_process') as send:
            for path,body in (('/api/sessions/100/kill',{'confirmed':True}),('/api/sessions/kill-stale',{'confirmed':True,'pids':[100]})):
                self.assertEqual(self.post(path,body).status_code,404)
            with self.assertRaises(ControlError):
                self.controller.dispatch({'op':'kill','pid':100,'confirmed':True},uid=999,web_uid=999)
            send.assert_not_called()

    def test_real_controller_preview_execute_replay_and_result_protocol(self):
        identifier=process_identity(self.snap.processes[100])
        detail=self.get('/api/targets/'+identifier)
        self.assertEqual(detail.status_code,200)
        preview=self.post('/api/actions/preview',{'target_id':identifier})
        self.assertEqual(preview.status_code,200)
        token=preview.json()['id']
        with patch('wsl_resource_guard.processes.signal_verified_process',return_value=True) as send:
            first=self.post('/api/actions/'+token+'/execute',{'confirmed':True})
            again=self.post('/api/actions/'+token+'/execute',{'confirmed':True})
        self.assertEqual(first.status_code,200);self.assertEqual(again.status_code,200)
        self.assertEqual(send.call_count,2)
        status=self.get('/api/actions/'+token)
        self.assertEqual(status.json()['status'],'remaining')
        self.assertNotIn('members',status.json())
        self.assertNotIn('signature',status.json())

    def test_csrf_and_confirmation_are_required_for_new_actions(self):
        identifier=process_identity(self.snap.processes[100])
        self.assertEqual(self.post('/api/actions/preview',{'target_id':identifier},token=False).status_code,403)
        preview=self.post('/api/actions/preview',{'target_id':identifier}).json()
        for body in ({},[],{'confirmed':'true'}):
            self.assertEqual(self.post('/api/actions/'+preview['id']+'/execute',body).status_code,400)

    def test_unknown_and_reused_targets_are_not_connected(self):
        identifier=process_identity(self.snap.processes[100])
        self.snap.processes[100].start_ticks+=1
        self.assertEqual(self.get('/api/targets/'+identifier).status_code,404)
        self.assertEqual(self.get('/api/incidents?id='+'a'*32).status_code,404)

    def test_incident_decision_is_scoped_and_does_not_resolve(self):
        store=reconcile({},[condition(),condition('warning.session.100')],self.snap,metrics(),Settings(),boot='fixture')
        atomic_write(self.path/'incidents.json',store)
        identifier=store['incidents'][0]['id']
        result=self.post('/api/incidents/'+identifier+'/decision',{'choice':'defer','minutes':30})
        self.assertEqual(result.status_code,200)
        self.assertEqual(read_store(self.path/'incidents.json')['incidents'][0]['state'],'active')
        decisions=json.loads((self.path/'shared/incident-decisions.json').read_text())
        self.assertEqual(list(decisions),[identifier])


if __name__ == '__main__':
    unittest.main()
