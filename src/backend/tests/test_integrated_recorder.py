# -*- coding: utf-8 -*-
"""内置一体化录制核心（platforms / engine / js_runtime）单元测试。"""
from __future__ import annotations

import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app import settings
from app.recorder_core.engine import IntegratedRecorderEngine, build_ffmpeg_command
from app.recorder_core.platforms import (
    RecorderSettings,
    StreamProbeResult,
    clean_anchor_name,
    probe_stream,
    quality_code,
    resolve_proxy,
)
from app.recorder_core.upstream import JS_SCRIPT_PATH, js_runtime
from app.services.url_config import RoomLine


class _FakeFFmpegProc:
    def __init__(self, *, exit_on_q: bool = True, stderr_lines: list[bytes] | None = None, code: int = 0) -> None:
        self.pid = 424242
        self._exit_on_q = exit_on_q
        self._code = code
        self.returncode = code
        self._done = threading.Event()
        self.stdin_received = bytearray()
        self.terminated = False
        self.killed = False
        self._stderr_lines = list(stderr_lines or [])
        self.stdin = self
        self.stderr = self

    def write(self, data: bytes) -> int:
        self.stdin_received.extend(data)
        if self._exit_on_q and b"q" in data:
            self._done.set()
        return len(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass

    def readline(self) -> bytes:
        if self._stderr_lines:
            return self._stderr_lines.pop(0)
        self._done.wait(timeout=1.0)
        return b""

    def poll(self) -> int | None:
        return self._code if self._done.is_set() else None

    def terminate(self) -> None:
        self.terminated = True
        self._done.set()

    def kill(self) -> None:
        self.killed = True
        self._done.set()

    def wait(self, timeout: float | None = None) -> int:
        self._done.wait(timeout=timeout)
        return self._code


class IntegratedRecorderTests(unittest.TestCase):
    def test_platform_helpers_and_custom_stream_probe(self):
        self.assertEqual(quality_code("原画"), "OD")
        self.assertEqual(quality_code("高清"), "HD")
        self.assertEqual(clean_anchor_name("主播/测试:名称"), "主播_测试_名称")

        cfg = RecorderSettings(use_proxy=True, proxy_addr="http://127.0.0.1:7890")
        self.assertEqual(resolve_proxy("https://www.tiktok.com/@demo/live", cfg), "http://127.0.0.1:7890")
        self.assertIsNone(resolve_proxy("https://live.douyin.com/123456", cfg))

        custom = probe_stream("https://example.invalid/live/demo.m3u8", "原画", cfg)
        self.assertEqual(custom.platform, "自定义录制直播")
        self.assertTrue(custom.is_live)
        self.assertEqual(custom.record_url, "https://example.invalid/live/demo.m3u8")

        unknown = probe_stream("https://example.invalid/not-a-platform", "原画", cfg)
        self.assertEqual(unknown.platform, "未知平台")
        self.assertIsNotNone(unknown.error)

    def test_build_ffmpeg_command_preserves_ts_without_transcoding(self):
        probe = StreamProbeResult(
            platform="抖音直播",
            url="https://live.douyin.com/10001",
            anchor_name="测试主播",
            is_live=True,
            record_url="https://stream.invalid/live.flv",
            proxy_addr="http://127.0.0.1:7890",
            headers="referer:https://example.invalid",
        )
        cfg = RecorderSettings(video_save_type="TS", split_video_by_time=True, split_time=1800)
        cmd, target = build_ffmpeg_command(Path("ffmpeg.exe"), probe, Path("C:/staging"), "测试主播", cfg)
        self.assertEqual(cmd[0], "ffmpeg.exe")
        self.assertIn("-http_proxy", cmd)
        self.assertIn("-headers", cmd)
        self.assertIn("-c:v", cmd)
        self.assertEqual(cmd[cmd.index("-c:v") + 1], "copy")
        self.assertEqual(cmd[cmd.index("-c:a") + 1], "copy")
        self.assertEqual(cmd[cmd.index("-segment_format") + 1], "mpegts")
        self.assertTrue(target.name.endswith("_%03d.ts"))

    def test_js_runtime_executes_vendored_scripts_via_v8(self):
        xbogus_src = (JS_SCRIPT_PATH / "x-bogus.js").read_text(encoding="utf-8")
        token = js_runtime.compile(xbogus_src).call("sign", "aid=6383&live_id=1", "Mozilla/5.0")
        self.assertIsInstance(token, str)
        self.assertTrue(len(token) > 10)

        liveme_src = (JS_SCRIPT_PATH / "liveme.js").read_text(encoding="utf-8")
        result = js_runtime.compile(liveme_src).call("sign", "123456789", str(JS_SCRIPT_PATH / "crypto-js.min.js"))
        self.assertIsInstance(result, dict)
        self.assertIn("lm_s_sign", result)

    def test_engine_lifecycle_sync_and_graceful_stop(self):
        room_a = RoomLine(1, True, "原画", "https://live.douyin.com/10001", "", False, "https://live.douyin.com/10001")
        room_b = RoomLine(2, True, "原画", "https://live.douyin.com/10002", "主播乙", False, "https://live.douyin.com/10002")
        fake_proc = _FakeFFmpegProc(exit_on_q=True)
        exited = []

        def fake_probe(url, quality, cfg):
            if url == room_a.url:
                return StreamProbeResult(
                    platform="抖音直播", url=url, anchor_name="主播甲",
                    is_live=True, record_url="https://stream.invalid/a.flv",
                )
            return StreamProbeResult(platform="抖音直播", url=url, anchor_name="主播乙", is_live=False)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_ffmpeg = root / "ffmpeg.exe"
            fake_ffmpeg.write_bytes(b"exe")
            staging = root / "staging"
            staging.mkdir()

            engine = IntegratedRecorderEngine(probe_fn=fake_probe, on_exit=exited.append)
            with (
                patch.object(settings, "ffmpeg_executable", return_value=fake_ffmpeg),
                patch("app.recorder_core.engine.file_scanner.checked_staging_root", return_value=staging),
                patch("app.recorder_core.engine.load_recorder_settings", return_value=RecorderSettings(delay_seconds=60)),
                patch("app.recorder_core.engine.subprocess.Popen", return_value=fake_proc),
            ):
                engine.start([room_a])
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    snap = {row["url"]: row for row in engine.room_snapshot()}
                    if snap.get(room_a.url, {}).get("status") == "recording":
                        break
                    time.sleep(0.05)
                snap = {row["url"]: row for row in engine.room_snapshot()}
                self.assertEqual(snap[room_a.url]["status"], "recording")
                self.assertEqual(snap[room_a.url]["display_name"], "主播甲")
                self.assertEqual([r.anchor_name for r in engine.room_aliases()], ["主播甲"])
                self.assertEqual(engine.active_ffmpeg_pids(), [fake_proc.pid])

                # 热切换名单：停掉 room_a、新增 room_b（即时生效）
                engine.sync_rooms([room_b])
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    snap = {row["url"]: row for row in engine.room_snapshot()}
                    if snap.get(room_b.url, {}).get("status") == "waiting" and b"q" in fake_proc.stdin_received:
                        break
                    time.sleep(0.05)
                self.assertIn(b"q", fake_proc.stdin_received)
                self.assertEqual(snap[room_b.url]["status"], "waiting")

                result = engine.stop(graceful_only=True, timeout=5)
                self.assertTrue(result["ok"])
                self.assertFalse(engine.isalive())
                self.assertEqual(exited, [0])

    def test_engine_graceful_stop_timeout_respects_graceful_only(self):
        room = RoomLine(1, True, "原画", "https://live.douyin.com/20001", "卡住主播", False, "https://live.douyin.com/20001")
        stuck = _FakeFFmpegProc(exit_on_q=False)

        def fake_probe(url, quality, cfg):
            return StreamProbeResult(
                platform="抖音直播", url=url, anchor_name="卡住主播",
                is_live=True, record_url="https://stream.invalid/stuck.flv",
            )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_ffmpeg = root / "ffmpeg.exe"
            fake_ffmpeg.write_bytes(b"exe")
            staging = root / "staging"
            staging.mkdir()

            engine = IntegratedRecorderEngine(probe_fn=fake_probe)
            with (
                patch.object(settings, "ffmpeg_executable", return_value=fake_ffmpeg),
                patch("app.recorder_core.engine.file_scanner.checked_staging_root", return_value=staging),
                patch("app.recorder_core.engine.load_recorder_settings", return_value=RecorderSettings(delay_seconds=60)),
                patch("app.recorder_core.engine.subprocess.Popen", return_value=stuck),
            ):
                engine.start([room])
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and not engine.active_ffmpeg_pids():
                    time.sleep(0.05)
                with self.assertRaises(RuntimeError):
                    engine.stop(graceful_only=True, timeout=0.6)
                self.assertFalse(stuck.terminated)
                self.assertFalse(stuck.killed)

                # 允许强杀时应能彻底收尾
                forced = engine.stop(graceful_only=False, timeout=0.5)
                self.assertTrue(forced.get("forced") or forced.get("ok"))
                self.assertFalse(engine.isalive())

    def test_ffmpeg_abnormal_exit_marks_finished_and_requests_quick_recheck(self):
        room = RoomLine(1, True, "原画", "https://live.douyin.com/30001", "断流主播", False, "https://live.douyin.com/30001")
        probe = StreamProbeResult(
            platform="抖音直播", url=room.url, anchor_name="断流主播",
            is_live=True, record_url="https://stream.invalid/cut.flv",
        )
        crashed = _FakeFFmpegProc(exit_on_q=False, code=1)
        crashed._done.set()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_ffmpeg = root / "ffmpeg.exe"
            fake_ffmpeg.write_bytes(b"exe")
            staging = root / "staging"
            staging.mkdir()

            engine = IntegratedRecorderEngine()
            from app.recorder_core.engine import _RoomWorker
            worker = _RoomWorker(key="k1", room=room)
            with (
                patch.object(settings, "ffmpeg_executable", return_value=fake_ffmpeg),
                patch("app.recorder_core.engine.file_scanner.checked_staging_root", return_value=staging),
                patch("app.recorder_core.engine.subprocess.Popen", return_value=crashed),
            ):
                should_quick_recheck = engine._record_live_stream(
                    worker, room, probe, "断流主播", "原画", RecorderSettings()
                )
            self.assertTrue(should_quick_recheck)
            snap = {row["url"]: row for row in engine.room_snapshot()}
            self.assertEqual(snap[room.url]["status"], "finished")

    def test_multi_platform_short_and_mobile_urls_are_recognized_consistently(self):
        from app.recorder_core import platforms as rec_platforms

        for url in (
            "https://douyu.com/9999",
            "https://m.douyu.com/9999",
            "https://huya.com/lpl",
            "https://m.huya.com/lpl",
            "https://twitch.tv/shroud",
            "https://m.live.bilibili.com/21452505",
        ):
            self.assertTrue(
                any(token in url for token in rec_platforms._SUPPORTED_TOKENS),
                f"录制路由未识别合法链接：{url}",
            )

    def test_update_room_hot_syncs_metadata_without_toggling_running_engine(self):
        from app.api.routes_rooms import update_room
        from app.models.schemas import RoomUpdate
        from app.services.process_manager import process_manager

        url = "https://live.douyin.com/40001"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            url_ini = root / "URL_config.ini"
            url_ini.write_text(f"原画,{url},主播: 旧名\n", encoding="utf-8")
            fake_proc = _FakeFFmpegProc(exit_on_q=True)

            def fake_probe(u, quality, cfg):
                return StreamProbeResult(
                    platform="抖音直播", url=u, anchor_name="旧名",
                    is_live=True, record_url="https://stream.invalid/live.flv",
                )

            fake_ffmpeg = root / "ffmpeg.exe"
            fake_ffmpeg.write_bytes(b"exe")
            staging = root / "staging"
            staging.mkdir()
            engine = IntegratedRecorderEngine(probe_fn=fake_probe)
            try:
                with (
                    patch.object(settings, "URL_CONFIG_INI", url_ini),
                    patch.object(settings, "APP_BACKUP_DIR", root / "backups"),
                    patch.object(settings, "ffmpeg_executable", return_value=fake_ffmpeg),
                    patch("app.recorder_core.engine.file_scanner.checked_staging_root", return_value=staging),
                    patch("app.recorder_core.engine.load_recorder_settings", return_value=RecorderSettings(delay_seconds=60)),
                    patch("app.recorder_core.engine.subprocess.Popen", return_value=fake_proc),
                    patch.object(process_manager, "_proc", engine),
                    patch.object(process_manager, "session_rooms", None),
                ):
                    room = RoomLine(1, True, "原画", url, "旧名", False, f"原画,{url},主播: 旧名")
                    engine.start([room])
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline and not engine.active_ffmpeg_pids():
                        time.sleep(0.05)

                    # 运行中修改画质与备注（甚至保存态 enabled=False），仅热更新元数据而不强行停录
                    update_room(1, RoomUpdate(quality="高清", anchor_name="新名", enabled=False), url)
                    worker = next(iter(engine._workers.values()))
                    self.assertEqual(worker.room.quality, "高清")
                    self.assertEqual(worker.room.anchor_name, "新名")
                    self.assertFalse(worker.stop_event.is_set())
            finally:
                engine.stop(graceful_only=False, timeout=2)


if __name__ == "__main__":
    unittest.main()
