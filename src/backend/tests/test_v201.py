"""关机无控制台句柄、重连场次和规范目录回归，不执行真实关机。"""
import json
import os
import time
import subprocess
from datetime import datetime
from unittest.mock import patch
from test_regressions import FilesCase
from app.services import recording_sessions as sessions
from app.services.recording_layout import RecordingLayout, safe_name
from app.services.system_actions import SystemActions
from app.services.identity import remember, room_key
from app.services.recording_library import folder_library


class FixTests(FilesCase):
    def stamp(self, day, hour):
        return int(datetime.fromisoformat(day+'T'+hour).timestamp()*1000)

    def test_shutdown_uses_null_input_without_force(self):
        with patch('app.services.system_actions.subprocess.run') as run:
            SystemActions().shutdown()
        self.assertEqual(run.call_args.kwargs['stdin'],subprocess.DEVNULL)
        self.assertEqual(run.call_args.args[0][-3:],['/s','/t','0'])
        self.assertNotIn('/f',run.call_args.args[0])

    def test_shutdown_reports_return_code(self):
        with patch('app.services.system_actions.subprocess.run',side_effect=subprocess.CalledProcessError(5,['stub'],stderr=b'denied')):
            with self.assertRaisesRegex(RuntimeError,'5.*denied'):SystemActions().shutdown()

    def test_reconnect_after_midnight_and_reload_keep_first_day(self):
        first=sessions.assign(self.root,'room1','主播',self.stamp('2026-11-21','23:40:00'))
        second=sessions.assign(self.root,'room1','主播改名',self.stamp('2026-11-22','00:06:00'))
        self.assertEqual(first,second)
        self.assertEqual(second.parent.name,'2026-11-21')
        self.assertTrue((self.root/'recording-sessions.json').exists())

    def test_confirmed_end_starts_new_session_but_old_run_stays(self):
        old=self.stamp('2026-11-21','23:40:00'); first=sessions.assign(self.root,'room1','主播',old)
        sessions.end(self.root,'room1',self.stamp('2026-11-22','00:30:00'))
        new=sessions.assign(self.root,'room1','主播',self.stamp('2026-11-22','01:00:00'))
        self.assertEqual(new.parent.name,'2026-11-22')
        self.assertEqual(sessions.assign(self.root,'room1','主播',old),first)

    def test_name_width_is_normalized_before_path_sanitizing(self):
        self.assertEqual(safe_name('主播（名字）'),safe_name('主播(名字)'))
        self.assertNotIn('/',safe_name('主播／名字'))

    def test_midnight_restarts_archive_and_library_use_original_date(self):
        from app.services import file_scanner
        remember('https://example.invalid/room1','主播（名字）')
        paths=[]
        for day,hour in [('2026-11-21','23-40-00'),('2026-11-22','00-06-00')]:
            p=file_scanner.get_staging_root()/f'主播(名字)_{day}_{hour}_000.ts'
            p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(b'unchanged TS');os.utime(p,(time.time()-60,time.time()-60));paths.append(p)
        self.assertEqual(RecordingLayout().archive(False,[]).moved,2)
        parent=self.root/'2026-11-21/主播(名字)/直播回放'
        self.assertEqual(len(list(parent.glob('*.ts'))),2)
        self.assertTrue(all(p.read_bytes()==b'unchanged TS' for p in parent.glob('*.ts')))
        self.assertEqual([g['label'] for g in folder_library()['groups']],['2026-11-21'])

    def test_corrupt_session_registry_is_not_overwritten(self):
        p=self.root/'recording-sessions.json';p.write_text('{broken')
        with self.assertRaises(ValueError):sessions.assign(self.root,'room1','主播',1)
        self.assertEqual(p.read_text(),'{broken')

    def test_only_explicit_offline_status_ends_broadcast(self):
        from types import SimpleNamespace
        from app.services.danmaku.manager import DanmakuManager
        url='https://example.invalid/room1';owner=room_key(url)
        sessions.assign(self.root,owner,'主播',self.stamp('2026-11-21','23:00:00'))
        manager=DanmakuManager();session=SimpleNamespace(url=url,web_rid='room1',mode='independent')
        manager.sessions['room1']=session
        for state in ('connected','error','waiting'):
            manager._on_status(session,{'state':state})
        data=json.loads((self.root/'recording-sessions.json').read_text(encoding='utf-8'))
        self.assertTrue(all('ended_at' not in room for room in data['rooms'].values()))
        manager._on_status(session,{'state':'offline'})
        data=json.loads((self.root/'recording-sessions.json').read_text(encoding='utf-8'))
        self.assertTrue(all('ended_at' in room for room in data['rooms'].values()))

    def test_end_before_first_archive_does_not_lose_boundary(self):
        boundary=self.stamp('2026-11-22','00:30:00')
        sessions.end(self.root,'room1',boundary)
        late=sessions.assign(self.root,'room1','主播',self.stamp('2026-11-21','23:00:00'))
        new=sessions.assign(self.root,'room1','主播',self.stamp('2026-11-22','01:00:00'))
        self.assertNotEqual(late,new)
