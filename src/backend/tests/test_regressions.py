r"""离线回归：临时目录、模拟网络，不读取真实凭证或启动真实录制器。

运行：.venv\Scripts\python.exe -B -m unittest discover -s tests -v
"""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from app import settings
from app.services import safe_io
from app.services.danmaku import store, timeline
from app.services.danmaku.client import DanmakuClient
from app.services.danmaku.manager import DanmakuManager, _RoomSession
from app.services.log_bus import LogBus
from app.services.process_manager import ProcessManager


class FilesCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.root = Path(self.temp.name)
        self.backups = self.root / "backups"
        self.config = self.root / "config.ini"
        self.config.write_text("[录制设置]\n视频分段时间(秒) = 3600\n", encoding="utf-8")
        self.patches = [
            patch.object(settings, 'BACKEND_DIR', self.root),
            patch.object(store, "CONFIG_PATH", self.root / "danmaku.json"),
            patch.object(settings, "CONFIG_INI", self.config),
            patch.object(settings, "URL_CONFIG_INI", self.root / "URL_config.ini"),
            patch.object(settings, "APP_BACKUP_DIR", self.backups),
            patch("app.services.file_scanner.get_save_root", return_value=self.root),
            patch("app.services.file_scanner.get_staging_root", return_value=self.root / ".录制缓存"),
        ]
        for item in self.patches:
            item.start()
        store.forget_cookie()

    def tearDown(self):
        store.forget_cookie()
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def video(self, name="主播_2026-11-17_10-00-00_000.ts"):
        folder = self.root / "主播"
        folder.mkdir(exist_ok=True)
        path = folder / name
        path.write_bytes(b"fake media")
        os.utime(path, (time.time() - 60, time.time() - 60))
        return path

    def source(self, day, events, anchor="主播"):
        path = self.root / "弹幕" / anchor / f"{day}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = [{"type": "meta", "name": anchor}, *events]
        path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")
        return path


class TimelineTests(FilesCase):
    def test_overlap_assigns_message_once_across_midnight_and_refreshes_old_srt(self):
        from app.services import archive_journal, file_scanner

        first = self.video("主播_2026-11-17_23-59-40_000.ts")
        start = timeline.parse_segment(first)["start_ms"]
        self.source("2026-11-18", [{"type": "chat", "platform_room_id": "123",
                                   "message_id": "88", "ts": start + 23000,
                                   "platform_at_ms": start + 23000, "content": "只分配一次"}])
        clocks = {(first, file_scanner.file_fingerprint(first.lstat())):
                  {"start_ms": start, "start_basis": "segment_file_created", "duration_ms": 30000}}
        with patch.object(archive_journal, "media_clocks", return_value=clocks):
            saved = timeline.align_video(first, output_format="srt")
        self.assertEqual(saved["count"], 1)
        second = self.video("主播_2026-11-18_00-00-00_000.ts")
        clocks[second, file_scanner.file_fingerprint(second.lstat())] = {
            "start_ms": start + 20000, "start_basis": "segment_file_created", "duration_ms": 30000}
        with patch.object(archive_journal, "media_clocks", return_value=clocks):
            earlier = timeline.align_video(first, output_format="srt")
            later = timeline.align_video(second, output_format="srt")
        self.assertTrue(earlier["subtitle_overlap_estimated"])
        self.assertEqual(earlier["end_ms"], start + 30000)
        self.assertEqual(earlier["subtitle_end_ms"], start + 20000)
        self.assertEqual(earlier["count"], 0)
        self.assertEqual(Path(earlier["file"]).read_text(encoding="utf-8"), "")
        self.assertEqual(later["count"], 1)
        self.assertIn("00:00:03,000", Path(later["file"]).read_text(encoding="utf-8"))

    def test_independent_segment_keeps_gap_and_deduplicates_delayed_chat(self):
        from app.services import archive_journal, file_scanner

        video = self.video("主播_2026-11-17_10-00-00_002.ts")
        before = video.read_bytes()
        start = timeline.parse_segment(video)["start_ms"] + 40000
        first = {"type": "chat", "platform_room_id": "123", "message_id": "1",
                 "platform_at_ms": start + 2000, "ts": start + 2000, "content": "补发内容"}
        self.source("2026-11-17", [
            first, {**first, "ts": start + 25000},
            {"type": "chat", "ts": start + 31000, "content": "重连后"},
            {"type": "chat", "ts": start - 1000, "content": "录像缺段"},
        ])
        clock = {"start_ms": start, "start_basis": "segment_file_created", "duration_ms": 60000,
                 "media_start_pts_ms": 1400}
        key = (video, file_scanner.file_fingerprint(video.lstat()))
        with patch.object(archive_journal, "media_clocks", return_value={key: clock}):
            result = timeline.align_video(video, output_format="srt")
        srt = Path(result["file"]).read_text(encoding="utf-8")
        self.assertEqual(result["start_ms"], start)
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["estimated_event_count"], 1)
        self.assertEqual(srt.count("补发内容"), 1)
        self.assertIn("00:00:02,000 --> 00:00:06,000", srt)
        self.assertIn("00:00:31,000 --> 00:00:35,000", srt)
        self.assertNotIn("录像缺段", srt)
        self.assertEqual(video.read_bytes(), before)

    def test_srt_groups_same_second_and_clamps_to_video_end(self):
        events = [
            {"ts": 1500, "type": "chat", "user": "甲", "content": "一"},
            {"ts": 1800, "type": "chat", "user": "乙", "content": "二"},
            {"ts": 3600, "type": "gift", "user": "丙", "content": "花"},
        ]
        text = timeline.format_srt(events, 1000, 4000)
        self.assertIn("00:00:00,500 --> 00:00:02,600", text)
        self.assertIn("甲: 一\n乙: 二", text)
        self.assertIn("00:00:02,600 --> 00:00:03,000", text)
        self.assertEqual(timeline.format_srt([], 1000, 4000), "")

    def test_srt_export_and_file_list_are_supported(self):
        from app.api.routes_danmaku import list_danmaku_files
        a = self.video()
        start = timeline.parse_segment(a)["start_ms"]
        self.source("2026-11-17", [{"ts": start + 1000, "type": "chat", "user": "甲", "content": "字幕"}])
        with patch.object(timeline, "media_duration", return_value=60):
            result = timeline.align_video(a, output_format="srt")
        self.assertEqual(result["format"], "srt")
        self.assertTrue(result["file"].endswith(".弹幕.srt"))
        self.assertIn("00:00:01,000 --> 00:00:05,000", Path(result["file"]).read_text(encoding="utf-8"))
        self.assertIn("srt", [item["kind"] for item in list_danmaku_files()["files"]])

    def test_unsupported_subtitle_format_is_rejected(self):
        from app.api.routes_danmaku import _format
        from fastapi import HTTPException
        with self.assertRaises(HTTPException) as raised:
            _format({"format": "exe"})
        self.assertEqual(raised.exception.status_code, 422)

    def test_storage_summary_and_uncreated_directory(self):
        from app.services import file_scanner
        video = self.video()
        summary = file_scanner.storage_summary(time.time() - 120)
        self.assertEqual(summary["media_count"], 1)
        self.assertEqual(summary["session_updated_count"], 1)
        self.assertEqual(summary["latest"]["name"], video.name)
        with patch.object(file_scanner, "get_save_root", return_value=self.root / "not-created"):
            empty = file_scanner.storage_summary()
        self.assertFalse(empty["exists"])
        self.assertIsNone(empty["latest"])
        self.assertIsNotNone(empty["free_bytes"])

    def test_shutdown_cancels_directory_processing(self):
        a = self.video()
        with patch.object(timeline, "media_duration") as probe:
            self.assertEqual(timeline.build_segments(a.parent, "2026-11-17", cancelled=lambda: True), [])
        probe.assert_not_called()

    def test_recent_alignment_groups_variants_and_refreshes_source(self):
        a = self.video()
        self.video("主播_2026-11-17_10-00-00_000.mp4")
        source = self.source("2026-11-17", [{"ts": timeline.parse_segment(a)["start_ms"], "type": "chat"}])
        manager = DanmakuManager()
        with patch.object(timeline, "media_duration", return_value=60), patch.object(timeline, "build_segments", wraps=timeline.build_segments) as build:
            self.assertEqual(len(manager.align_recent()), 1)
            self.assertEqual(build.call_count, 1)
            self.assertEqual(manager.align_recent(), [])
            with source.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"ts": timeline.parse_segment(a)["start_ms"] + 1000, "type": "chat"}) + "\n")
            self.assertEqual(manager.align_recent()[0]["count"], 2)

    def test_numbered_segments_and_duplicate_formats(self):
        a = self.video()
        b = self.video("主播_2026-11-17_10-00-00_001.ts")
        c = self.video("主播_2026-11-17_10-00-00_000.mp4")
        with patch.object(timeline, "media_duration", return_value=3600):
            result = {s["path"]: s for s in timeline.build_segments(a.parent, "2026-11-17")}
        self.assertEqual(result[a]["end_ms"] - result[a]["start_ms"], 3600000)
        self.assertEqual(result[a]["start_ms"], result[c]["start_ms"])
        self.assertEqual(result[a]["end_ms"], result[c]["end_ms"])
        self.assertEqual(result[b]["start_ms"], result[a]["end_ms"])

    def test_real_duration_wins_over_default(self):
        a = self.video()
        with patch.object(timeline, "media_duration", return_value=3700):
            bounds = timeline.build_segments(a.parent, "2026-11-17")[0]
        self.assertEqual(bounds["end_ms"] - bounds["start_ms"], 3700000)
        self.assertFalse(bounds["estimated"])

    def test_missing_earlier_segment_marks_start_as_estimated(self):
        a = self.video("主播_2026-11-17_10-00-00_002.ts")
        with patch.object(timeline, "media_duration", return_value=60):
            bounds = timeline.build_segments(a.parent, "2026-11-17")[0]
        self.assertTrue(bounds["estimated"])
        self.assertEqual(bounds['start_basis'], ['missing_segments'])
        self.assertEqual(bounds['duration_basis'], 'media_probe')
        self.assertEqual(bounds["start_ms"] - timeline.parse_segment(a)["start_ms"], 7200000)

    def test_fallback_uses_recording_configuration(self):
        a = self.video()
        with patch.object(timeline, "media_duration", return_value=None):
            bounds = timeline.build_segments(a.parent, "2026-11-17")[0]
        self.assertEqual(bounds["end_ms"] - bounds["start_ms"], 3600000)
        self.assertTrue(bounds["estimated"])
        self.assertEqual(bounds['duration_basis'], 'configured_duration')

    def test_srt_timing_metadata_is_bound_to_generated_file(self):
        video = self.video()
        start = timeline.parse_segment(video)['start_ms']
        self.source('2026-11-17', [{'type': 'chat', 'ts': start + 1000, 'content': 'estimated'}])
        with patch.object(timeline, 'media_duration', return_value=None):
            result = timeline.align_video(video, output_format='srt')
        subtitle = Path(result['file'])
        self.assertTrue(result['estimated'])
        self.assertTrue(timeline.read_subtitle_timing(self.root, subtitle)['estimated'])
        self.assertIn('estimated', subtitle.read_text(encoding='utf-8'))
        subtitle.write_text('edited subtitle', encoding='utf-8')
        self.assertEqual(timeline.read_subtitle_timing(self.root, subtitle), {})

    def test_timing_write_failure_keeps_srt_and_allows_repair_without_rewrite(self):
        from app.api.routes_danmaku import align
        from app.services.recording_library import segment_detail

        video = self.video()
        start = timeline.parse_segment(video)['start_ms']
        self.source('2026-11-17', [{'type': 'chat', 'ts': start + 1000, 'content': '保留字幕'}])
        payload = {'rel_path': video.relative_to(self.root).as_posix(), 'format': 'srt'}
        write = safe_io.atomic_write

        def fail_timing(path, content, **kwargs):
            if path.name.endswith('.时间轴.json'):
                raise PermissionError('fixture: denied timing write')
            return write(path, content, **kwargs)

        with patch.object(timeline, 'media_duration', return_value=60):
            with patch.object(safe_io, 'atomic_write', side_effect=fail_timing):
                created = align(payload)
            subtitle = Path(created['file'])
            before, changed_at = subtitle.read_bytes(), subtitle.stat().st_mtime_ns
            self.assertIn('保留字幕', before.decode('utf-8'))
            self.assertTrue(created['ok'])
            self.assertEqual((created['subtitle_status'], created['timing_status']), ('generated', 'failed'))
            self.assertTrue(segment_detail(self.root, video)['subtitle_timing_missing'])
            repaired = align({**payload, 'missing_only': True})
            self.assertEqual((repaired['subtitle_status'], repaired['timing_status']), ('existing', 'saved'))
            self.assertFalse(segment_detail(self.root, video)['subtitle_timing_missing'])
            self.assertEqual((subtitle.read_bytes(), subtitle.stat().st_mtime_ns), (before, changed_at))
            subtitle.write_text('手工修改的字幕', encoding='utf-8')
            unmatched = align({**payload, 'timing_only': True})
            self.assertEqual(unmatched['code'], 'timing_mismatch')
            self.assertEqual(subtitle.read_text(encoding='utf-8'), '手工修改的字幕')

    def test_library_enables_next_day_only_subtitles_for_single_and_batch(self):
        from app.api.routes_danmaku import align
        from app.services.recording_library import folder_library, segment_detail

        first = self.video('主播_2026-11-16_23-59-00_000.ts')
        second = self.video('主播_2026-11-16_23-58-00_000.ts')
        end_at_midnight = self.video('主播_2026-11-16_23-57-00_000.ts')
        start = timeline.parse_segment(first)['start_ms']
        self.source('2026-11-17', [{'type': 'chat', 'ts': start + 61000, 'content': '次日弹幕'}])
        with patch.object(timeline, '_probe_duration', return_value=180):
            self.assertEqual(segment_detail(self.root, first)['subtitle'], '待确认')
            group = folder_library()['groups'][0]['children'][0]
            by_path = {row['rel_path']: row['subtitle'] for row in group['segments']}
            self.assertEqual(by_path[second.relative_to(self.root).as_posix()], '待确认')
            for video, missing_only in ((first, False), (second, True)):
                result = align({'rel_path': video.relative_to(self.root).as_posix(), 'format': 'srt', 'missing_only': missing_only})
                self.assertEqual(result['count'], 1)
                self.assertIn('次日弹幕', Path(result['file']).read_text(encoding='utf-8'))
            self.assertEqual(segment_detail(self.root, end_at_midnight)['subtitle'], '无弹幕数据')

    def test_active_file_is_not_aligned(self):
        a = self.video()
        os.utime(a, None)
        self.assertFalse(timeline.align_video(a)["ok"])

    def test_cross_midnight_and_half_open_bounds(self):
        a = self.video("主播_2026-11-16_23-59-00_000.ts")
        start = timeline.parse_segment(a)["start_ms"]
        self.source("2026-11-16", [{"ts": start, "type": "chat", "user": "甲", "content": "开始"}])
        self.source("2026-11-17", [
            {"ts": start + 61000, "type": "chat", "user": "乙", "content": "次日"},
            {"ts": start + 120000, "type": "chat", "content": "终点不包含"},
        ])
        with patch.object(timeline, "media_duration", return_value=120):
            result = timeline.align_video(a)
        text = Path(result["txt"]).read_text(encoding="utf-8")
        self.assertEqual(result["count"], 2)
        self.assertIn("[00:01:01] 乙: 次日", text)
        self.assertNotIn("终点不包含", text)

    def test_unrelated_unique_source_is_rejected(self):
        self.source("2026-11-17", [{"ts": 1}], anchor="别人")
        self.assertIsNone(timeline.find_jsonl("主播", "2026-11-17"))

    def test_source_alias_is_recognized(self):
        path = self.source("2026-11-17", [], anchor="真实昵称")
        path.write_text(json.dumps({"type": "meta", "name": "真实昵称", "alias": "主播"}) + "\n", encoding="utf-8")
        self.assertEqual(timeline.find_jsonl("主播", "2026-11-17"), path)

    def test_cache_invalidates_when_source_or_bounds_change(self):
        a = self.video()
        start = timeline.parse_segment(a)["start_ms"]
        source = self.source("2026-11-17", [{"ts": start + 1000, "type": "chat", "content": "一"}])
        with patch.object(timeline, "media_duration", return_value=120):
            self.assertEqual(timeline.align_video(a)["count"], 1)
            self.assertEqual(timeline.align_video(a)["msg"], "已是最新")
            with source.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"ts": start + 100000, "type": "chat", "content": "二"}) + "\n")
            self.assertEqual(timeline.align_video(a)["count"], 2)
        with patch.object(timeline, "media_duration", return_value=60):
            self.assertEqual(timeline.align_video(a)["count"], 1)

    def test_event_cache_reuses_daily_jsonl(self):
        a = self.video()
        b = self.video("主播_2026-11-17_10-00-00_001.ts")
        self.source("2026-11-17", [{"ts": timeline.parse_segment(a)["start_ms"], "type": "chat"}])
        cache = {}
        with patch.object(timeline, "media_duration", return_value=60), patch.object(timeline, "load_events", wraps=timeline.load_events) as load:
            timeline.align_video(a, event_cache=cache)
            timeline.align_video(b, event_cache=cache)
        self.assertEqual(load.call_count, 1)


class PersistenceTests(FilesCase):
    def test_cookie_is_memory_only_and_legacy_backups_are_scrubbed(self):
        old = {"cookie": "TEST_SECRET", "rooms": {}, "auto_align": True}
        store.CONFIG_PATH.write_text(json.dumps(old), encoding="utf-8")
        self.backups.mkdir()
        historical = self.backups / "danmaku.json_old"
        historical.write_text(json.dumps(old), encoding="utf-8")
        store.update_cookie("SESSION_TEST")
        store.update_room("https://live.douyin.com/123456", enabled=True)
        self.assertEqual(store.load_config()["cookie"], "SESSION_TEST")
        for path in [store.CONFIG_PATH, *self.backups.iterdir()]:
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("TEST_SECRET", text)
            self.assertNotIn("SESSION_TEST", text)
        store.update_cookie("")
        self.assertEqual(store.load_config()["cookie"], "")

    def test_concurrent_room_updates_are_not_lost(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda index: store.update_room(f"room-{index}", enabled=True), range(24)))
        self.assertEqual(len(store.load_config()["rooms"]), 24)
        self.assertEqual(len(list(self.backups.iterdir())), 23)
        self.assertFalse(list(self.root.glob("*.tmp")))

    def test_atomic_failure_preserves_existing_file(self):
        path = self.root / "file.txt"
        path.write_text("original", encoding="utf-8")
        with patch.object(safe_io.os, "replace", side_effect=OSError("failure")):
            with self.assertRaises(OSError):
                safe_io.atomic_write(path, "replacement")
        self.assertEqual(path.read_text(), "original")
        self.assertFalse(list(self.root.glob("*.tmp")))

    def test_room_option_normalization_handles_invalid_shape(self):
        self.assertEqual(store._normalize_room("invalid")["types"], store.DEFAULT_TYPES)


class CollectionTests(FilesCase):
    def client(self):
        return DanmakuClient("123456", lambda _: None, lambda _: None)

    def test_stop_during_resolution_does_not_create_websocket(self):
        client = self.client()
        client._resolve_room = client.stop
        with patch("app.services.danmaku.client.websocket.WebSocketApp") as factory:
            client._run()
        factory.assert_not_called()
        self.assertEqual(client.status()["state"], "stopped")

    def test_stop_during_signing_does_not_create_websocket(self):
        client = self.client()
        client._resolve_room = Mock()
        with patch("app.services.danmaku.client.generate_signature", side_effect=lambda _: client.stop()), patch("app.services.danmaku.client.websocket.WebSocketApp") as factory:
            client._run()
        factory.assert_not_called()

    def test_late_on_open_closes_connection(self):
        client = self.client()
        client.stop()
        ws = Mock()
        client._on_open(ws)
        ws.close.assert_called_once()
        self.assertIsNone(client._heartbeat_thread)

    def test_reconnect_discards_room_id(self):
        client = self.client()
        client.room_id = "STALE"
        def resolve():
            self.assertEqual(client.room_id, "")
            client.stop()
        client._resolve_room = resolve
        client._run()

    def test_storage_error_is_visible_and_rate_limited(self):
        session = _RoomSession("https://live.douyin.com/123456", "123456", ["chat"], "主播")
        with patch("builtins.open", side_effect=PermissionError("private details")), patch("app.services.danmaku.manager.log_bus.emit") as emit:
            session._append({"ts": int(time.time() * 1000), "type": "chat"})
            session._append({"ts": int(time.time() * 1000), "type": "chat"})
        self.assertTrue(session.status()["storage_error"])
        self.assertNotIn("private details", session.status()["storage_error"])
        self.assertEqual(emit.call_count, 1)

    def test_stopped_session_cannot_reopen_output(self):
        session = _RoomSession("https://live.douyin.com/123456", "123456", ["chat"], "主播")
        session.stop()
        with patch("builtins.open") as opened:
            session._on_event({"type": "chat", "content": "late"})
        opened.assert_not_called()

    def test_shutdown_blocks_new_collections(self):
        manager = DanmakuManager()
        manager.shutdown()
        self.assertFalse(manager.start_room("https://live.douyin.com/123456")["ok"])

    def test_manual_start_preserves_configured_alias_for_source_matching(self):
        from app.services.url_config import parse_line
        manager = DanmakuManager()
        room = parse_line("https://live.douyin.com/123456,主播: 自定义备注", 1)
        with patch("app.services.url_config.load", return_value=[room]), patch("app.services.danmaku.manager._RoomSession") as factory, patch.object(manager, "_ensure_align_thread"):
            manager.start_room(room.url)
        self.assertEqual(factory.call_args.args[3], "自定义备注")


class LifecycleTests(unittest.TestCase):
    def test_shutdown_interrupts_and_waits_for_recorder(self):
        manager = ProcessManager()
        proc = Mock()
        proc.isalive.side_effect = [True, False]
        proc.exitstatus = 1
        manager._proc = proc
        self.assertTrue(manager.shutdown()["ok"])
        proc.write.assert_called_once_with("\x03")
        with self.assertRaises(RuntimeError):
            manager.start()

    def test_application_shutdown_order(self):
        from app.api import routes_process
        events = []
        with patch.object(routes_process, "process_manager") as recorder, patch.object(routes_process, "danmaku_manager") as danmaku:
            danmaku.begin_shutdown.side_effect = lambda: events.append("block")
            recorder.shutdown.side_effect = lambda: events.append("recorder")
            danmaku.shutdown.side_effect = lambda: events.append("collection")
            routes_process.shutdown()
        self.assertEqual(events, ["block", "recorder", "collection"])

    def test_collection_shutdown_runs_if_recorder_stop_fails(self):
        from app.api import routes_process
        with patch.object(routes_process, "process_manager") as recorder, patch.object(routes_process, "danmaku_manager") as danmaku:
            recorder.shutdown.side_effect = RuntimeError("failure")
            with self.assertRaises(RuntimeError):
                routes_process.shutdown()
            danmaku.shutdown.assert_called_once()

    def test_openapi_preserves_decorated_request_models(self):
        from app.main import app
        schema = app.openapi()
        request = schema["paths"]["/api/rooms"]["post"]["requestBody"]
        self.assertIn("RoomIn", str(request))


class EventTests(unittest.IsolatedAsyncioTestCase):
    async def test_history_handover_is_ordered_and_deduplicated(self):
        from app.api import ws_logs
        bus = LogBus()
        bus.bind_loop(asyncio.get_running_loop())
        bus.emit("history", kind="recorder")
        received = []
        disconnect = asyncio.Event()
        class Ws:
            async def accept(self): pass
            async def receive(self):
                await disconnect.wait()
                return {"type": "websocket.disconnect"}
            async def send_json(self, event):
                received.append(event)
                if len(received) == 1:
                    bus.emit("during history", kind="recorder")
                    await asyncio.sleep(0)
                else:
                    disconnect.set()
        with patch.object(ws_logs, "log_bus", bus):
            await asyncio.wait_for(ws_logs.websocket_logs(Ws()), timeout=2)
        self.assertEqual([e["seq"] for e in received], [1, 2])
        self.assertEqual([e["historical"] for e in received], [True, False])
        self.assertFalse(bus._subscribers)

    async def test_idle_disconnect_unsubscribes(self):
        from app.api import ws_logs
        bus = LogBus()
        class Ws:
            async def accept(self): pass
            async def receive(self): return {"type": "websocket.disconnect"}
        with patch.object(ws_logs, "log_bus", bus):
            await asyncio.wait_for(ws_logs.websocket_logs(Ws()), timeout=1)
        self.assertFalse(bus._subscribers)

    async def test_concurrent_emit_keeps_unique_monotonic_sequences(self):
        bus = LogBus()
        def publish(index): bus.emit(str(index), kind="danmaku")
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(publish, range(500)))
        self.assertEqual([e["seq"] for e in bus.snapshot_history()], list(range(1, 501)))


if __name__ == "__main__":
    unittest.main()
