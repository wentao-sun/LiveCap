"""状态串位、写入证据、日期归档及公共目录保护的隔离回归。"""
import os
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from test_regressions import FilesCase
from app import settings
from app.services import file_scanner, room_states
from app.services.log_parser import LogParser
from app.services.recording_activity import RecordingActivity
from app.services.recording_layout import RecordingLayout, prepare
from app.services.recording_library import folder_library
from app.services import recording_sessions
from app.services.identity import room_key
from app.services.danmaku import store
from app.services.file_scanner import get_save_root as actual_save_root, get_staging_root as actual_staging_root


class V2Tests(FilesCase):
    def setUp(self):
        super().setUp()
        self.urls = ['https://live.douyin.com/' + str(100000 + i) for i in range(6)]
        settings.URL_CONFIG_INI.write_text('\n'.join(f'{url},主播: 主播R{i+1}' for i, url in enumerate(self.urls)), encoding='utf-8')

    def snapshot(self, states=(), files=()):
        with (patch.object(room_states.process_manager, 'status', return_value={'running': True, 'rooms': list(states), 'start_time': time.time()-30}),
              patch.object(room_states.danmaku_manager, 'status', return_value={'rooms': []}),
              patch.object(room_states.recording_activity, 'sample', return_value=list(files)),
              patch('app.services.automation.automation.snapshot', return_value={'plans': []})):
            return room_states.snapshot()

    def staged(self, stem='主播R1_2026-11-20_10-00-00_000.ts'):
        path = file_scanner.get_staging_root() / '平台/主播' / stem
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'ts-preserved')
        return path

    def test_overlapping_status_polls_share_one_sample_and_later_polls_are_fresh(self):
        sampling = threading.Event()
        second_entered = threading.Event()
        release = threading.Event()
        stamps = iter((1, 2, 3, 4, 5))

        def tick():
            stamp = next(stamps)
            if stamp == 2:
                second_entered.set()
            return stamp

        def sample():
            sampling.set()
            if not release.wait(3):
                raise RuntimeError('test never released status sampling')
            return object()

        with (patch.object(room_states, 'time', SimpleNamespace(monotonic=tick)),
              patch.object(room_states, '_poll_result', None),
              patch.object(room_states, '_poll_completed', 0.0),
              patch.object(room_states, 'snapshot', side_effect=sample) as compute,
              ThreadPoolExecutor(max_workers=2) as pool):
            first = pool.submit(room_states.poll_snapshot)
            self.assertTrue(sampling.wait(3))
            second = pool.submit(room_states.poll_snapshot)
            self.assertTrue(second_entered.wait(3))
            release.set()
            self.assertIs(first.result(timeout=3), second.result(timeout=3))
            self.assertIsNot(room_states.poll_snapshot(), first.result())
            self.assertEqual(compute.call_count, 2)

    def test_serial_reordering_never_assigns_another_rooms_url(self):
        parser = LogParser()
        parser.bound_urls = {str(i+1): url for i, url in enumerate(self.urls)}
        for serial, owner in [(5,6),(4,1),(3,4)]:
            parser.feed(f'序号{serial} 主播R{owner}[流畅] 正在录制中')
        self.assertTrue(all(s['url'] is None for s in parser.room_snapshot()))
        data = self.snapshot(parser.room_snapshot())
        self.assertEqual([r['live_state'] for r in data['rooms']], ['live','unknown','unknown','live','unknown','live'])
        self.assertEqual(data['summary']['recording'], 0)
        self.assertEqual(data['summary']['preparing'], 3)

    def test_serial_changes_keep_one_named_state(self):
        parser = LogParser()
        parser.feed('序号1 主播R1 等待直播')
        parser.feed('序号6：主播R1[流畅] 正在录制中')
        self.assertEqual(len(parser.room_snapshot()), 1)
        self.assertEqual(parser.room_snapshot()[0]['status'], 'recording')

    def test_growth_confirms_recording_and_pause_does_not_mean_offline(self):
        path = self.staged()
        activity = RecordingActivity()
        started = time.time()-5
        self.assertFalse(activity.sample(started, True, force=True)[0]['writing'])
        path.write_bytes(path.read_bytes()+b'new-data')
        samples = activity.sample(started, True, force=True)
        self.assertTrue(samples[0]['writing'])
        states = [{'display_name':'主播R1', 'status':'recording', 'confirmed_at':time.time()}]
        row = self.snapshot(states, samples)['rooms'][0]
        self.assertEqual(row['status'], 'recording')
        self.assertEqual(row['current_file']['size'], path.stat().st_size)
        samples[0] = {**samples[0], 'writing':False, 'last_growth_at':time.time()-20}
        row = self.snapshot(states, samples)['rooms'][0]
        self.assertEqual(row['status'], 'paused')
        self.assertEqual(row['live_state'], 'live')
        self.assertEqual(activity.sample(started, False), [])

    def test_recording_log_without_file_remains_unconfirmed(self):
        states = [{'display_name':'主播R1', 'status':'recording', 'confirmed_at':time.time(), 'state_since':time.time()-40}]
        row = self.snapshot(states)['rooms'][0]
        self.assertEqual(row['status'], 'unknown')
        self.assertEqual(row['live_state'], 'live')
        self.assertIsNone(row['current_file'])

    def test_failed_checks_keep_last_offline_confirmation_then_show_uncertainty(self):
        parser = LogParser()
        url = self.urls[0]
        parser.feed("序号1 主播R1 等待直播")
        confirmed = self.snapshot(parser.room_snapshot())["rooms"][0]["confirmed_at"]
        for failures in range(1, 4):
            parser.feed(f"序号{failures} 网址内容获取失败,进行重试中...获取失败的地址是:('原画', '{url}', '主播: 主播R1')")
            row = self.snapshot(parser.room_snapshot())["rooms"][0]
            self.assertEqual(row["confirmed_at"], confirmed)
            if failures < 3:
                self.assertEqual((row["live_state"], row["status"], row["probe_status"]),
                                 ("offline", "waiting", "retrying"))
        self.assertEqual((row["live_state"], row["status"], row["probe_status"]),
                         ("unknown", "unknown", "delayed"))
        store.update_room(url, enabled=True, mode="follow")
        parser.feed("序号1 主播R1 正在直播中")
        snapshot = self.snapshot(parser.room_snapshot())
        row = snapshot["rooms"][0]
        self.assertEqual((row["live_state"], row["probe_status"]), ("live", None))
        self.assertEqual(row["danmaku"], snapshot["danmaku_rooms"][0])
        self.assertEqual(row["danmaku"]["state"], "pending_connection")

    def test_segment_completion_does_not_confirm_platform_offline(self):
        parser = LogParser()
        parser.feed("序号1 主播R1 正在直播中")
        parser.feed("主播R1 2026-12-05_20-30-00 直播录制完成")
        row = self.snapshot(parser.room_snapshot())["rooms"][0]
        self.assertEqual((row["recorder_state"], row["live_state"], row["status"]),
                         ("finished", "unknown", "unknown"))
        parser.feed("序号1 主播R1 等待直播")
        row = self.snapshot(parser.room_snapshot())["rooms"][0]
        self.assertEqual((row["live_state"], row["status"]), ("offline", "waiting"))

    def test_stalled_write_awaits_new_live_evidence_and_respects_explicit_offline(self):
        now = time.time()
        media = {"alias_key": "主播r1", "writing": False, "last_growth_at": now - 75,
                 "start_ms": 1, "mtime": now - 75}
        state = {"url": self.urls[0], "status": "recording", "confirmed_at": now - 5,
                 "live_checked_at": now - 90}
        row = self.snapshot([state], [media])["rooms"][0]
        self.assertTrue(row["write_live_recheck"])
        state["live_checked_at"] = now - 8
        row = self.snapshot([state], [media])["rooms"][0]
        self.assertFalse(row["write_live_recheck"])
        with patch.object(room_states.danmaku_manager, "platform_offline_at", return_value=now - 2):
            row = self.snapshot([state], [media])["rooms"][0]
        self.assertEqual((row["live_state"], row["status"], row["live_verified_at"]), ("offline", "waiting", 0))
        self.assertFalse(row["write_live_recheck"])

    def test_same_nickname_does_not_claim_another_rooms_media(self):
        settings.URL_CONFIG_INI.write_text('\n'.join(f'{url},主播: 同名' for url in self.urls[:2]),encoding='utf-8')
        fake = {'alias_key':'同名','writing':True,'last_growth_at':time.time(),'start_ms':1,'mtime':time.time()}
        data = self.snapshot([{'display_name':'同名','status':'recording','confirmed_at':time.time()}],[fake])
        self.assertTrue(all(r['status']=='checking' for r in data['rooms']))
        self.assertTrue(all(r['current_file'] is None for r in data['rooms']))

    def test_summary_partitions_exact_snapshot(self):
        data = self.snapshot([{'display_name':'主播R2','status':'waiting','confirmed_at':time.time()}])
        keys = ['recording','waiting','preparing','paused','checking','unknown','stopping','stopped','error']
        self.assertEqual(sum(data['summary'][k] for k in keys), len(data['rooms']))
        self.assertEqual(data['summary']['waiting'], 1)
        self.assertEqual(data['summary']['monitoring'], 6)

    def test_cache_is_separate_and_prepare_is_idempotent(self):
        # 不 mock 公共根推断，验证持久保存公共位置而录制器写向缓存。
        self.config.write_text('[录制设置]\n' + settings.SAVE_PATH_KEY + ' = ' + str(self.root) + '\n', encoding='utf-8')
        with patch.object(settings,'shared_download_root',return_value=None), patch.object(file_scanner,'get_save_root',actual_save_root):
            prepare()
            self.assertEqual(actual_save_root(),self.root.resolve())
            first=self.config.read_bytes()
            prepare()
            self.assertEqual(first,self.config.read_bytes())
        from app.services import ini_editor
        values=ini_editor.get_values(ini_editor.load_file(self.config))['录制设置']
        self.assertEqual(values[settings.PUBLIC_PATH_KEY],str(self.root.resolve()))
        self.assertEqual(values[settings.SAVE_PATH_KEY],str(file_scanner.get_staging_root().resolve()))
        self.assertEqual(file_scanner.scan_files(),[])

    def test_real_cache_root_is_outside_public_on_same_volume(self):
        staging=actual_staging_root()
        self.assertFalse(staging.is_relative_to(self.root))
        self.assertEqual(staging.drive,self.root.drive)

    def test_saving_settings_while_running_keeps_recorder_on_cache(self):
        from app.api.routes_config import update_config, get_config
        from app.services import ini_editor
        prepare()
        with patch('app.services.process_manager.process_manager.is_running',return_value=True):
            update_config({'changes':{'录制设置':{settings.SAVE_PATH_KEY:str(self.root)}},'expected_revision':get_config()['revision']})
        values=ini_editor.get_values(ini_editor.load_file(self.config))['录制设置']
        self.assertEqual(values[settings.SAVE_PATH_KEY],str(file_scanner.get_staging_root().resolve()))
        public=next(s for s in get_config()['sections'] if s['name']=='录制设置')['values']
        self.assertEqual(public[settings.SAVE_PATH_KEY],str(self.root))
        self.assertNotIn(settings.PUBLIC_PATH_KEY,public)

    def test_legacy_public_media_is_not_automatically_reorganized(self):
        old=self.video();self.assertEqual(RecordingLayout().archive(False,[]).moved,0)
        self.assertTrue(old.exists())

    def test_finished_segment_moves_while_current_segment_stays(self):
        first=self.staged();last=self.staged('主播R1_2026-11-20_10-00-00_001.ts')
        for p in (first,last):os.utime(p,(time.time()-60,time.time()-60))
        result=RecordingLayout().archive(True,[{'display_name':'主播R1','status':'recording'}])
        self.assertEqual(result.moved,1);self.assertTrue(last.exists())
        self.assertEqual((self.root/'2026-11-20/主播R1/直播回放'/first.name).read_bytes(),b'ts-preserved')

    def test_multiple_same_day_sessions_share_anchor_folder_and_read_subtitles(self):
        from datetime import datetime
        for hour in (10, 12):
            video = self.staged(f'主播R1_2026-11-20_{hour:02}-00-00_000.ts')
            os.utime(video, (time.time()-60, time.time()-60))
            self.assertEqual(RecordingLayout().archive(False, []).moved, 1)
            recording_sessions.end(self.root, room_key(self.urls[0]), int(datetime(2026, 11, 20, hour, 30).timestamp() * 1000))
        videos=list((self.root/'2026-11-20/主播R1/直播回放').glob('*.ts'))
        self.assertEqual(len(videos),2)
        for video in videos:store.segment_output_path(video,'srt').write_text('字幕',encoding='utf-8')
        data=folder_library();day=data['groups'][0];anchor=day['children'][0]
        self.assertEqual(day['label'],'2026-11-20');self.assertEqual(anchor['label'],'主播R1')
        self.assertEqual(anchor['session_count'],2);self.assertEqual(anchor['subtitle_count'],2)
        self.assertEqual(anchor['children'][1]['file_count'],2)

    def test_open_current_rejects_untrusted_path(self):
        from app.api.routes_files import open_current
        from fastapi import HTTPException
        with patch('app.services.room_states.snapshot',return_value={'rooms':[{'url':self.urls[0],'current_file':{'absolute_path':str(self.root.parent/'outside.ts')}}]}):
            with self.assertRaises(HTTPException) as denied:open_current(self.urls[0])
        self.assertEqual(denied.exception.status_code,403)
