"""新目录读取与原位移动回归。"""
import importlib.util
import json
import os
import time
from pathlib import Path
from unittest.mock import patch
from test_regressions import FilesCase
from app.services.danmaku import timeline, store
from app.services import file_scanner
from app.services.archive_inventory import archive_inventory
from app.services.recording_library import library, folder_library


class LayoutTests(FilesCase):
    def test_date_tree_groups_legacy_sessions_without_moving_files(self):
        for name, day in [('甲主播', '19'), ('甲主播', '20'), ('乙主播', '20')]:
            folder = self.root / name / f'2026-11-{day}_10-00-00'
            (folder / '录像').mkdir(parents=True)
            stem = f'{name}_2026-11-{day}_10-00-00_000'
            video = folder / '录像' / (stem + '.ts')
            video.write_bytes(b'original-ts')
            (folder / '弹幕').mkdir()
            (folder / '弹幕' / (stem + '.弹幕.srt')).write_text('subtitle', encoding='utf-8')
            (folder / '弹幕' / (f'2026-11-{day}_capture.jsonl')).write_text('{}\n', encoding='utf-8')
        data = folder_library(anchor='甲主播', page_size=1)
        self.assertEqual(data['total'], 2)
        group = data['groups'][0]
        self.assertEqual(group['label'], '2026-11-20')
        anchor = group['children'][0]
        self.assertEqual(anchor['label'], '甲主播')
        self.assertEqual(anchor['subtitle_count'], 1)
        self.assertEqual([f['label'] for f in anchor['children']], ['直播回放', '弹幕'])
        self.assertEqual(len(anchor['children'][1]['children']), 2)
        self.assertEqual(folder_library(page=2, page_size=1)['groups'][0]['label'], '2026-11-19')
        self.assertEqual(len(folder_library(date='2026-11-20')['groups'][0]['children']), 2)
        self.assertEqual(folder_library(query='capture')['total'], 2)
        self.assertTrue(video.exists())

    def test_folder_tree_includes_independent_danmaku_without_video(self):
        raw = self.root / '仅弹幕主播/2026-11-20_10-00-00_仅弹幕/弹幕/2026-11-20.jsonl'
        raw.parent.mkdir(parents=True)
        raw.write_text('{}\n', encoding='utf-8')
        data = folder_library()
        self.assertEqual(data['anchors'], ['仅弹幕主播'])
        session = data['groups'][0]['children'][0]
        self.assertEqual(session['segment_count'], 0)
        self.assertEqual(session['children'][0]['label'], '弹幕')
        self.assertEqual(session['children'][0]['children'][0]['rel_path'], raw.relative_to(self.root).as_posix())
        filtered = folder_library(query='没有这个主播')
        self.assertEqual(filtered['total'], 0)
        self.assertTrue(filtered['has_archive'])

    def test_folder_library_scans_once_and_hydrates_only_selected_anchors(self):
        for name, day in [('A', '20'), ('B', '19')]:
            folder = self.root / name / f'2026-11-{day}_10-00-00/录像'
            folder.mkdir(parents=True)
            video = folder / f'{name}_2026-11-{day}_10-00-00_000.ts'
            video.write_bytes(b'media')
            os.utime(video, (time.time() - 60, time.time() - 60))
            self.source(f'2026-11-{day}', [], anchor=name)
        with (patch.object(file_scanner, 'iter_files', wraps=file_scanner.iter_files) as scan,
              patch.object(timeline, 'media_duration', return_value=60),
              patch.object(timeline, 'find_jsonls', wraps=timeline.find_jsonls) as sources):
            page = folder_library(page_size=1)
        self.assertEqual(page['total'], 2)
        self.assertEqual(page['groups'][0]['label'], '2026-11-20')
        self.assertEqual(scan.call_count, 1)
        self.assertEqual([call.args[0] for call in sources.call_args_list], ['A'])

    def test_inventory_reuses_walk_and_applies_known_writes_and_manual_refresh(self):
        first = self.video()
        with patch.object(file_scanner, 'iter_files', wraps=file_scanner.iter_files) as walk:
            self.assertEqual(folder_library()['groups'][0]['segment_count'], 1)
            second = self.video('主播_2026-11-17_10-00-00_001.ts')
            archive_inventory.note(second)
            self.assertEqual(folder_library(query='主播')['groups'][0]['segment_count'], 2)
            first.unlink()
            archive_inventory.note(first)
            self.assertEqual(library()['sessions'][0]['segment_count'], 1)
            self.assertEqual(walk.call_count, 1)
            self.video('主播_2026-11-17_10-00-00_002.ts')
            self.assertEqual(folder_library(refresh=True)['groups'][0]['segment_count'], 2)
            self.assertEqual(walk.call_count, 2)

    def test_library_filter_and_detail_reuse_duration_cache_without_probing(self):
        from app.services.recording_library import segment_detail

        video = self.video('主播_2026-11-17_23-59-00_000.ts')
        self.video('主播_2026-11-17_22-11-00_000.ts')
        self.video('主播_2026-11-17_22-10-00_000.ts')
        self.source('2026-11-18', [])
        with patch.object(timeline, '_probe_duration', return_value=120) as probe:
            def selected():
                return folder_library(query='23-59-00')['groups'][0]['children'][0]['segments'][0]

            self.assertEqual(selected()['subtitle'], '待确认')
            self.assertEqual(segment_detail(self.root, video)['subtitle'], '待确认')
            probe.assert_not_called()
            self.assertEqual(timeline.media_duration(video), 120)
            self.assertEqual(selected()['subtitle'], '可生成')
            self.assertEqual(segment_detail(self.root, video)['subtitle'], '可生成')
            old = video.stat()
            with video.open('ab') as handle:
                handle.write(b'changed')
            os.utime(video, ns=(old.st_atime_ns, old.st_mtime_ns))
            self.assertEqual(selected()['subtitle'], '待确认')
            probe.assert_called_once_with(str(video))

    def test_timeline_scan_keeps_filtered_recording_when_siblings_move_or_are_denied(self):
        video = self.video('主播_2026-11-17_23-59-00_000.ts')
        moved = self.video('主播_2026-11-17_22-10-00_000.ts')
        denied = self.video('主播_2026-11-17_22-11-00_000.ts')
        self.source('2026-11-18', [])
        iterdir, lstat = Path.iterdir, Path.lstat

        def remove_after_enumerating(path):
            items = list(iterdir(path))
            if path == video.parent and moved in items:
                moved.rename(self.root / moved.name)
            return iter(items)

        def deny_one(path):
            if path == denied:
                raise PermissionError('fixture: file is busy')
            return lstat(path)

        with (patch.object(Path, 'iterdir', remove_after_enumerating), patch.object(Path, 'lstat', deny_one),
              patch.object(timeline, '_probe_duration') as probe):
            response = folder_library(query='23-59-00')
        probe.assert_not_called()
        self.assertEqual((response['scan_state'], response['scan_skipped']), ('partial', 2))
        segments = response['groups'][0]['children'][0]['segments']
        self.assertEqual([row['rel_path'] for row in segments], [video.relative_to(self.root).as_posix()])

    def test_timeline_probe_skips_a_recording_moved_after_stat(self):
        selected = self.video('主播_2026-11-17_23-59-00_000.ts')
        moved = self.video('主播_2026-11-17_22-10-00_000.ts')
        report = file_scanner.ScanReport()

        def probe(path):
            if Path(path) == moved:
                moved.rename(self.root / moved.name)
            return 120

        with patch.object(timeline, '_probe_duration', side_effect=probe):
            entries = timeline.build_segments(selected.parent, '2026-11-17', report=report)
        self.assertEqual([piece['path'] for piece in entries], [selected])
        self.assertEqual(report.result(), {'scan_state': 'partial', 'scan_skipped': 1})

    def test_folder_tree_legacy_layout_and_directory_boundary(self):
        from app.api.routes_files import open_directory
        from fastapi import HTTPException
        video = self.video()
        subtitle = store.segment_output_path(video, 'srt')
        subtitle.write_text('legacy', encoding='utf-8')
        data = folder_library()
        self.assertEqual(data['groups'][0]['label'], '2026-11-17')
        self.assertEqual(data['groups'][0]['children'][0]['children'][1]['file_count'], 1)
        with self.assertRaises(HTTPException) as denied:
            open_directory('../')
        self.assertEqual(denied.exception.status_code, 403)
        with patch('app.api.routes_files.subprocess.Popen') as launch:
            open_directory('主播')
        self.assertEqual(launch.call_args.args[0], ['explorer.exe', str(video.parent)])

    def test_new_layout_subtitles_and_library_use_anchor_not_video_folder(self):
        folder = self.root / '主播/2026-11-19_10-00-00/录像'
        folder.mkdir(parents=True)
        video = folder / '主播_2026-11-19_10-00-00_000.ts'
        video.write_bytes(b'media')
        os.utime(video, (time.time() - 60, time.time() - 60))
        source = folder.parent / '弹幕/2026-11-19.jsonl'
        source.parent.mkdir()
        began = timeline.parse_segment(video)['start_ms']
        source.write_text(json.dumps({'type': 'meta', 'name': '主播'}) + '\n' + json.dumps({'type': 'chat', 'ts': began + 1000, 'content': '新目录字幕'}) + '\n', encoding='utf-8')
        with patch.object(timeline, 'media_duration', return_value=60):
            result = timeline.align_video(video, output_format='srt')
        self.assertTrue(result['ok'])
        self.assertEqual(Path(result['file']).parent, source.parent)
        self.assertIn('新目录字幕', Path(result['file']).read_text(encoding='utf-8'))
        item = library()['sessions'][0]
        self.assertEqual(item['anchor'], '主播')
        self.assertEqual(item['segments'][0]['subtitle'], '已生成')

    def test_migration_preserves_bytes_and_refuses_overwrite(self):
        script = Path(__file__).resolve().parents[2] / 'maintenance/organize_recordings.py'
        spec = importlib.util.spec_from_file_location('organize_recordings_test', script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        original = self.root / 'old/平台/主播'
        original.mkdir(parents=True)
        video = original / '主播_2026-11-19_10-00-00_000.mp4'
        subtitle = video.with_name(video.stem + '.弹幕.srt')
        video.write_bytes(b'preserved-video')
        subtitle.write_bytes(b'preserved-subtitle')
        for path in (video, subtitle):
            os.utime(path, (time.time() - 300, time.time() - 300))
        target = self.root / 'organized'
        plan = module.plan_moves([self.root / 'old'], target, self.root)
        self.assertEqual(len(plan['moves']), 2)
        report = module.execute(plan, self.root, self.root / 'report')
        self.assertEqual(report['moved'], 2)
        self.assertEqual((target / '主播/2026-11-19_10-00-00/录像' / video.name).read_bytes(), b'preserved-video')
        self.assertEqual((target / '主播/2026-11-19_10-00-00/弹幕' / subtitle.name).read_bytes(), b'preserved-subtitle')
        video.parent.mkdir(parents=True, exist_ok=True)
        video.write_bytes(b'do-not-overwrite')
        os.utime(video, (time.time() - 300, time.time() - 300))
        with self.assertRaises(FileExistsError):
            module.plan_moves([self.root / 'old'], target, self.root)
