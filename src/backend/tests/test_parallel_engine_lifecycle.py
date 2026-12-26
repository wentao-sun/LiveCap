# -*- coding: utf-8 -*-
"""Lane 1 并行修复：引擎生命周期 / 锁契约 / H-01/H-02/H-10/M-03 离线单元测试。

全部使用临时假文件与离线 stub：不连接真实直播间、不启动真实 FFmpeg、不触碰真实 TS。
"""
from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app import settings
from app.recorder_core.engine import IntegratedRecorderEngine, build_ffmpeg_command
from app.recorder_core.platforms import RecorderSettings, StreamProbeResult
from app.services.identity import room_key
from app.services.process_manager import ProcessManager
from app.services.url_config import RoomLine


class _FakeProc:
    """离线假 FFmpeg 子进程：不访问网络，stdout/stderr 用自管道占位。"""

    def __init__(self, *, exit_on_q: bool = True, code: int = 0, done: bool = False) -> None:
        self.pid = 424242
        self._exit_on_q = exit_on_q
        self._code = code
        self.returncode = code
        self._done = threading.Event()
        if done:
            self._done.set()
        self.stdin = self
        self.stderr = self
        self.terminated = False
        self.killed = False
        self.stdin_received = bytearray()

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
        self._done.wait(timeout=1.0)
        return b""

    def poll(self):
        return self._code if self._done.is_set() else None

    def terminate(self) -> None:
        self.terminated = True
        self._done.set()

    def kill(self) -> None:
        self.killed = True
        self._done.set()

    def wait(self, timeout=None):
        self._done.wait(timeout=timeout)
        return self._code


def _room(line_no: int = 1, url: str = "https://live.douyin.com/10001", name: str = "测试主播") -> RoomLine:
    return RoomLine(line_no, True, "原画", url, name, False, f"原画,{url},{name}")


def _live_probe(url: str) -> StreamProbeResult:
    return StreamProbeResult(
        platform="抖音直播", url=url, anchor_name="主播甲",
        is_live=True, record_url="https://stream.invalid/a.flv",
    )


class EngineLifecycleTests(unittest.TestCase):
    def _engine_patches(self, engine: IntegratedRecorderEngine, staging: Path, proc: _FakeProc):
        return (
            patch.object(settings, "ffmpeg_executable", return_value=staging.parent / "ffmpeg.exe"),
            patch("app.recorder_core.engine.file_scanner.checked_staging_root", return_value=staging),
            patch("app.recorder_core.engine.load_recorder_settings", return_value=RecorderSettings(delay_seconds=60)),
            patch("app.recorder_core.engine.subprocess.Popen", return_value=proc),
        )

    def test_build_command_m4a_segment_and_path_percent_cleanup(self):
        probe = StreamProbeResult(
            platform="抖音直播", url="https://live.douyin.com/1", anchor_name="主播%甲",
            is_live=True, record_url="https://stream.invalid/a.flv",
        )
        cfg = RecorderSettings(video_save_type="M4A", split_video_by_time=True, split_time=1800)
        cmd, target = build_ffmpeg_command(Path("ffmpeg.exe"), probe, Path("C:/staging"), "主播%甲", cfg)
        self.assertIn("-segment_format", cmd)
        self.assertEqual(cmd[cmd.index("-segment_format") + 1], "m4a")
        # 仅允许分段模板 %03d；除模板外的路径组件不得残留字面 %。
        self.assertIn("%03d", target.name)
        self.assertNotIn("%", target.name.replace("_%03d", ""))

    def test_active_monitoring_keys_returns_live_unstopped_room(self):
        proc = _FakeProc()

        def probe_fn(url, quality, cfg):
            return _live_probe(url)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ffmpeg = root / "ffmpeg.exe"
            ffmpeg.write_bytes(b"exe")
            staging = root / "staging"
            staging.mkdir()
            engine = IntegratedRecorderEngine(probe_fn=probe_fn)
            p1, p2, p3, p4 = self._engine_patches(engine, staging, proc)
            with p1, p2, p3, p4:
                engine.start([_room()])
                try:
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline and not engine.active_monitoring_keys():
                        time.sleep(0.05)
                    self.assertEqual(
                        engine.active_monitoring_keys(),
                        {room_key("https://live.douyin.com/10001")},
                    )
                finally:
                    engine.stop(graceful_only=False, timeout=2)

    def test_graceful_only_timeout_never_forces_kill_and_worker_stays_alive(self):
        stuck = _FakeProc(exit_on_q=False)

        def probe_fn(url, quality, cfg):
            return _live_probe(url)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ffmpeg = root / "ffmpeg.exe"
            ffmpeg.write_bytes(b"exe")
            staging = root / "staging"
            staging.mkdir()
            engine = IntegratedRecorderEngine(probe_fn=probe_fn)
            p1, p2, p3, p4 = self._engine_patches(engine, staging, stuck)
            with p1, p2, p3, p4:
                engine.start([_room()])
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and not engine.active_ffmpeg_pids():
                    time.sleep(0.05)
                with self.assertRaises(RuntimeError):
                    engine.stop(graceful_only=True, timeout=0.6)
                # H-02：优雅超时不强杀，worker 继续等待 FFmpeg 自行退出。
                self.assertFalse(stuck.terminated)
                self.assertFalse(stuck.killed)
                self.assertTrue(engine.isalive())
                forced = engine.stop(graceful_only=False, timeout=0.5)
                self.assertTrue(forced.get("forced") or forced.get("ok"))
                self.assertFalse(engine.isalive())

    def test_process_manager_manual_stop_flag_survives_graceful_timeout(self):
        pm = ProcessManager()
        fake = Mock(spec=IntegratedRecorderEngine)
        fake.isalive.return_value = True
        fake.exitstatus = None
        fake.stop.side_effect = RuntimeError("等待录像收尾超时")
        pm._proc = fake
        pm._manual_stop = False
        with self.assertRaises(RuntimeError):
            pm.stop(graceful_only=True)
        # H-01：超时不复位 _manual_stop，由后续退出回调统一收尾。
        self.assertTrue(pm._manual_stop)

    def test_was_live_end_session_only_on_offline_transition(self):
        sequence = {"i": 0}

        def probe_fn(url, quality, cfg):
            sequence["i"] += 1
            if sequence["i"] == 1:
                return _live_probe(url)
            return StreamProbeResult(
                platform="抖音直播", url=url, anchor_name="主播甲", is_live=False,
            )

        captured: list[str] = []

        def fake_end(root, owner=None, stamp=None):
            captured.append(owner)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ffmpeg = root / "ffmpeg.exe"
            ffmpeg.write_bytes(b"exe")
            staging = root / "staging"
            staging.mkdir()
            engine = IntegratedRecorderEngine(probe_fn=probe_fn)
            # 离线测试跳过录制后 30 秒复检等待，尽快走到下一轮离线探测。
            engine._wait_interruptible = lambda worker, seconds: False
            p1, p2, p3, p4 = self._engine_patches(engine, staging, _FakeProc(done=True))
            with p1, p2, p3, p4, \
                    patch("app.services.recording_sessions.end", side_effect=fake_end), \
                    patch("app.services.file_scanner.checked_save_root", return_value=root):
                engine.start([_room()])
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and not captured:
                    time.sleep(0.05)
                engine.stop(graceful_only=False, timeout=2)
        # H-10：登记场次结束使用 room_key（非完整 URL），且仅在确认离线跃迁时调用一次。
        self.assertEqual(captured, [room_key("https://live.douyin.com/10001")])

    def test_end_session_records_room_key_not_full_url(self):
        from app.recorder_core.engine import _RoomWorker

        engine = IntegratedRecorderEngine()
        room = _room()
        captured: list[str] = []
        with patch("app.services.recording_sessions.end",
                   side_effect=lambda root, owner=None, stamp=None: captured.append(owner)), \
                patch("app.services.file_scanner.checked_save_root",
                      return_value=Path(tempfile.mkdtemp())):
            worker = _RoomWorker(key=room_key(room.url), room=room)
            engine._end_session(worker, room)
        self.assertEqual(captured, [room_key(room.url)])

    def test_draining_worker_marks_pending_restart_without_overwriting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ffmpeg = root / "ffmpeg.exe"
            ffmpeg.write_bytes(b"exe")
            staging = root / "staging"
            staging.mkdir()
            engine = IntegratedRecorderEngine(probe_fn=lambda url, q, c: _live_probe(url))
            p1, p2, p3, p4 = self._engine_patches(engine, staging, _FakeProc())
            with p1, p2, p3, p4:
                engine.start([_room()])
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and not engine.active_monitoring_keys():
                    time.sleep(0.05)
                worker = next(iter(engine._alive_workers.values()))
                worker.stop_event.set()
                # 旧线程仍在收尾：不覆盖字典条目，仅标记延迟重启（M-03）。
                engine.sync_rooms([_room()])
                self.assertTrue(worker.pending_restart)
                self.assertIs(engine._workers[worker.key], worker)
                engine.stop(graceful_only=False, timeout=2)

    def test_finalize_exit_invokes_callback_once_per_run(self):
        calls: list[int] = []
        engine = IntegratedRecorderEngine(on_exit=calls.append)
        engine._finalize_exit(0)
        engine._finalize_exit(0)
        self.assertEqual(calls, [0])

    def test_archive_context_yields_running_states_exited_files_triple(self):
        pm = ProcessManager()
        pm._proc = Mock(isalive=Mock(return_value=False))
        pm._exited_files = {}
        with pm.archive_context() as triple:
            self.assertEqual(len(triple), 3)
            running, states, evidence = triple
            self.assertIsInstance(running, bool)
            self.assertIsInstance(states, list)
            self.assertIsInstance(evidence, dict)


if __name__ == "__main__":
    unittest.main()
