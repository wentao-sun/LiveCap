"""自动储存规则：只移动关闭的文件，TS 内容和扩展名不变。"""
import hashlib
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch
from test_regressions import FilesCase
from app.services import archive_journal, ini_editor
from app.services.recording_layout import RecordingLayout, prepare
from app.services.recording_library import folder_library, library
from app.services.stop_receipts import StopReceipts
from app.services.danmaku.manager import DanmakuManager, _RoomSession
from app.services.process_manager import ProcessManager
from app.services.danmaku import timeline


class AutomaticLayoutTests(FilesCase):
    def video(self, name='主播_2026-11-20_10-00-00_000.ts'):
        path = self.root / '.录制缓存/平台/主播' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'original TS bytes, never converted')
        os.utime(path, (time.time() - 60, time.time() - 60))
        return path

    def test_ts_archive_is_byte_identical_and_never_invokes_transcode(self):
        video = self.video()
        digest = hashlib.sha256(video.read_bytes()).hexdigest()
        layout = RecordingLayout()
        with (patch('app.services.danmaku.timeline.shutil.which', return_value='ffprobe'),
              patch('app.services.danmaku.timeline.subprocess.run', return_value=Mock(
                  stdout='{"format":{"duration":"2.00","start_time":"1.48"}}')) as probe):
            result = layout.archive(False, [])
            self.assertEqual(result.moved, 1)
            self.assertEqual(result.confirmed_sources, (str(video),))
        target = self.root / '2026-11-20/主播/直播回放' / video.name
        self.assertTrue(target.is_file())
        self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), digest)
        self.assertFalse(list(self.root.rglob('*.mp4')))
        probe.assert_called_once()
        args = probe.call_args.args[0]
        self.assertEqual(args[-1], str(video))
        self.assertIn('-show_entries', args)
        clock, = archive_journal.media_clocks(self.root).values()
        self.assertEqual(clock["media_start_pts_ms"], 1480)

    def test_archive_probe_does_not_hold_process_lock_and_rechecks_changed_file(self):
        video = self.video()
        layout = RecordingLayout()
        recorder = ProcessManager()
        entered, release = threading.Event(), threading.Event()

        def probe(path, *, timeout):
            entered.set()
            self.assertTrue(release.wait(3))
            return 2, 1.48

        with (patch("app.services.recording_layout.recording_layout", layout),
              patch("app.services.process_manager.process_manager", recorder),
              patch.object(timeline, "_probe_media", side_effect=probe),
              ThreadPoolExecutor(max_workers=1) as workers):
            archived = workers.submit(DanmakuManager().archive_completed)
            try:
                self.assertTrue(entered.wait(3))
                self.assertTrue(recorder._lock.acquire(timeout=0.5))
                try:
                    video.write_bytes(b"changed during probe")
                    os.utime(video, (time.time() - 60, time.time() - 60))
                finally:
                    recorder._lock.release()
            finally:
                release.set()
            result = archived.result(timeout=5)
        self.assertEqual(result.moved, 0)
        self.assertIn(str(video), result.open_files)

    def test_archive_probe_shares_batch_deadline(self):
        for index in range(3):
            self.video(f"主播_2026-11-20_10-00-00_{index:03d}.ts")
        now, budgets = 100, []

        def probe(path, *, timeout):
            nonlocal now
            budgets.append(timeout)
            now += min(2.5, timeout)

        with (patch("app.services.recording_layout.time.monotonic", side_effect=lambda: now),
              patch.object(timeline, "_probe_media", side_effect=probe)):
            self.assertEqual(len(RecordingLayout().probe_archive_clocks()), 2)
        self.assertEqual(budgets, [4, 1.5])

    def test_active_recording_is_not_moved(self):
        video = self.video()
        layout = RecordingLayout()
        self.assertEqual(layout.archive(True, [{'display_name': '主播', 'status': 'recording'}]).moved, 0)
        self.assertTrue(video.is_file())
        self.assertEqual(layout.archive(True, [{'display_name': '主播', 'status': 'finished'}]).moved, 1)

    def test_interrupted_before_move_keeps_active_segment_and_retries_after_stop(self):
        video = self.video()
        target = self.root / '2026-11-20/主播/直播回放' / video.name
        with patch('app.services.recording_layout.os.rename', side_effect=OSError('interrupted')):
            self.assertEqual(RecordingLayout().archive(False, []).pending, (str(video),))
        self.assertTrue(video.exists())
        self.assertEqual(RecordingLayout().archive(True, []).moved, 0)
        self.assertEqual(RecordingLayout().archive(False, []).moved, 1)
        self.assertEqual(target.read_bytes(), b'original TS bytes, never converted')

    def test_archived_room_identity_survives_name_collision_and_midnight_reconnect(self):
        from app import settings
        owner = 'https://live.douyin.com/111111'
        other = 'https://live.douyin.com/222222'
        settings.URL_CONFIG_INI.write_text(f'{owner},主播: 主播\n', encoding='utf-8')
        first = self.video('主播_2026-11-19_23-55-00_000.ts')
        second = self.video('主播_2026-11-20_00-02-00_000.ts')
        start = timeline.parse_segment(second)['start_ms']
        self.assertEqual(RecordingLayout().archive(False, []).moved, 2)
        scene = self.root / '2026-11-19/主播'
        settings.URL_CONFIG_INI.write_text(f'{owner},主播: 主播\n{other},主播: 主播\n', encoding='utf-8')
        for index, url in enumerate((owner, other)):
            path = scene / '弹幕' / f'2026-11-20_{index}.jsonl'
            path.write_text('\n'.join(json.dumps(event) for event in (
                {'type': 'meta', 'name': '主播', 'url': url},
                {'type': 'chat', 'ts': start + 1000, 'content': f'room-{index}'},
            )), encoding='utf-8')
        with patch.object(timeline, 'media_duration', return_value=60):
            aligned = timeline.align_video(scene / '直播回放' / second.name, output_format='srt')
        self.assertEqual(aligned['count'], 1)
        self.assertIn('room-0', Path(aligned['file']).read_text(encoding='utf-8'))
        self.assertNotIn('room-1', Path(aligned['file']).read_text(encoding='utf-8'))
        folder = folder_library()['groups'][0]
        self.assertEqual((folder['date'], folder['segment_count']), ('2026-11-19', 2))
        self.assertEqual(library()['total'], 1)
        self.assertEqual(folder_library(query='2026-11-20_1.jsonl')['groups'][0]['segment_count'], 0)
        receipt = StopReceipts()
        receipt.begin(started=timeline.parse_segment(first)['start_ms'] / 1000 - 1, urls=[owner])
        receipt.finish()
        self.assertEqual({row['name'] for row in receipt.snapshot()['files']}, {first.name, second.name})

    def test_interrupted_after_move_repairs_journal_and_stop_receipt(self):
        video = self.video()
        target = self.root / '2026-11-20/主播/直播回放' / video.name
        started = timeline.parse_segment(video)['start_ms'] / 1000 - 1
        append = archive_journal.append

        def interrupted(path, entry, phase):
            if phase == 'done':
                with path.open('ab') as handle:
                    handle.write(b'{"phase": "do')
                raise OSError('interrupted')
            append(path, entry, phase)

        with patch.object(archive_journal, 'append', side_effect=interrupted):
            self.assertEqual(RecordingLayout().archive(False, []).moved, 0)
        self.assertFalse(video.exists())
        result = RecordingLayout().archive(False, [])
        self.assertEqual(result.moved, 1)
        self.assertEqual(result.files[0].target, str(target))
        self.assertEqual(target.read_bytes(), b'original TS bytes, never converted')
        self.assertEqual(RecordingLayout().archive(False, []).moved, 0)
        receipt = StopReceipts()
        receipt.begin(started=started)
        receipt.finish()
        report = receipt.snapshot()
        self.assertEqual(report['stage'], 'archived')
        self.assertEqual([row['name'] for row in report['files']], [video.name])
        self.assertTrue(report['files'][0]['playable'])

    def test_recovery_rejects_target_with_changed_fingerprint(self):
        video = self.video()
        target = self.root / '2026-11-20/主播/直播回放' / video.name
        append = archive_journal.append

        def interrupted(path, entry, phase):
            if phase == 'done':
                raise OSError('interrupted')
            append(path, entry, phase)

        with patch.object(archive_journal, 'append', side_effect=interrupted):
            self.assertEqual(RecordingLayout().archive(False, []).moved, 0)
        os.utime(target, (time.time() - 120, time.time() - 120))
        self.assertEqual(RecordingLayout().archive(False, []).files, ())
        self.assertEqual(target.read_bytes(), b'original TS bytes, never converted')

    def test_recent_or_open_file_is_not_moved(self):
        video = self.video()
        os.utime(video, None)
        self.assertEqual(RecordingLayout().archive(False, []).open_files, (str(video),))
        os.utime(video, (time.time() - 60, time.time() - 60))
        with patch('app.services.recording_layout.closed', return_value=False):
            self.assertEqual(RecordingLayout().archive(False, []).open_files, (str(video),))
        self.assertTrue(video.exists())

    def test_target_conflict_preserves_both_files_and_other_recordings_continue(self):
        other = self.video('另一主播_2026-11-20_10-00-00_000.ts')
        video = self.video()
        os.utime(video, (time.time() - 40, time.time() - 40))
        target = self.root / '2026-11-20/主播/直播回放' / video.name
        target.parent.mkdir(parents=True)
        target.write_bytes(b'existing recording')
        result = RecordingLayout().archive(False, [])
        self.assertEqual(result.moved, 1)
        self.assertEqual(result.pending, (str(video),))
        self.assertFalse(other.exists())
        self.assertTrue(video.exists())
        self.assertEqual(target.read_bytes(), b'existing recording')

    def test_non_segmented_recording_has_a_session(self):
        video = self.video('主播_2026-11-20_10-00-00.ts')
        self.assertEqual(timeline.parse_segment(video)['index'], 0)
        self.assertEqual(RecordingLayout().archive(False, []).moved, 1)

    def test_same_name_across_rooms_keeps_danmaku_independent(self):
        from app import settings
        from app.services.identity import remember
        other = 'https://live.douyin.com/111111'
        requested = 'https://live.douyin.com/222222'
        remember(other, '主播')
        settings.URL_CONFIG_INI.write_text(f'{requested},主播: 主播\n', encoding='utf-8')
        video = self.video()
        stamp = timeline.parse_segment(video)['start_ms'] + 1000
        scene, bound = RecordingLayout().capture_scene(requested, '主播', '', stamp, stamp)
        self.assertFalse(bound)
        self.assertNotEqual(scene.name, '主播')
        self.assertEqual(scene.parent.name, '2026-11-20')

    def test_prepare_disables_postprocessing_without_changing_save_format(self):
        self.config.write_text('[录制设置]\n视频保存格式ts|mkv|flv|mp4|mp3音频|m4a音频 = ts\n录制完成后自动转为mp4格式 = 是\nmp4格式重新编码为h264 = 是\n', encoding='utf-8')
        prepare()
        values = ini_editor.get_values(ini_editor.load_file(self.config))['录制设置']
        self.assertEqual(values['录制完成后自动转为mp4格式'], '否')
        self.assertEqual(values['mp4格式重新编码为h264'], '否')
        self.assertEqual(values['视频保存格式ts|mkv|flv|mp4|mp3音频|m4a音频'], 'ts')

    def test_pending_danmaku_is_promoted_to_video_session(self):
        from app.services.recording_layout import recording_layout
        start = int(datetime(2026, 11, 20, 10).timestamp() * 1000)
        session = _RoomSession('https://live.douyin.com/123456', '123456', ['chat'], '主播')
        session._append({'type': 'chat', 'ts': start - 12 * 3600000, 'content': '录制前一秒'})
        old = session._output_path
        self.assertTrue(old.exists())
        self.video()
        recording_layout._index_time = 0
        session._append({'type': 'chat', 'ts': start + 1000, 'content': '录制后一秒'})
        session.stop()
        target = session._output_path
        self.assertEqual(target.parent, self.root / '2026-11-20/主播/弹幕')
        self.assertFalse(old.exists())
        self.assertFalse(old.parent.exists())
        text = ''.join(p.read_text(encoding='utf-8') for p in target.parent.glob('*.jsonl'))
        self.assertIn('录制前一秒', text)
        self.assertIn('录制后一秒', text)

    def test_cross_midnight_keeps_the_same_session(self):
        video = self.video('主播_2026-11-19_23-50-00_000.ts')
        session = _RoomSession('https://live.douyin.com/123456', '123456', ['chat'], '主播')
        start = timeline.parse_segment(video)['start_ms']
        session._append({'type': 'chat', 'ts': start + 1000, 'content': '午夜前'})
        first = session._output_path
        session._append({'type': 'chat', 'ts': start + 1200000, 'content': '午夜后'})
        session.stop()
        self.assertEqual(first.parent, session._output_path.parent)
        self.assertEqual(first.parent.parent.parent.name, '2026-11-19')

