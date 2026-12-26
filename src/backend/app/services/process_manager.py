# -*- coding: utf-8 -*-
"""内置一体化录制引擎生命周期管理（v3.0.0 起替代外部 ConPTY 进程管理）。

职责：
- 持有 IntegratedRecorderEngine 实例，按房间监测名单即时启停与直控 FFmpeg；
- 统一维护监测轮次、退出证据与归档锁上下文，保持与 room_states / automation / stop_receipts 完全兼容；
- 兼容历史单测中直接注入 mock `_proc` 或向 `parser` 喂入日志行的场景。
"""
from __future__ import annotations

import hashlib
import os
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, replace

from app import settings
from app.recorder_core.engine import IntegratedRecorderEngine
from app.services.log_bus import log_bus
from app.services.log_parser import LogParser


@dataclass(frozen=True)
class MonitoringRound:
    id: str
    started_at: float
    ended_at: float | None = None


class ProcessManager:
    def __init__(self) -> None:
        self._proc: IntegratedRecorderEngine | None = None
        self._lock = threading.RLock()
        self._closing = False
        self.parser = LogParser()
        self._start_time: float | None = None
        self._exit_code: int | None = None
        self._manual_stop = False
        self._requested_stop = None
        self._exit_deadline = 0.0
        self._monitoring: dict[str, MonitoringRound] = {}
        self._latest_rounds: dict[str, str] = {}
        self._run_rooms: set[str] = set()
        self._run_lower_bound: float | None = None
        self._exit_times: dict[float, float] = {}
        self._exited_files: dict = {}
        self.session_rooms: frozenset[str] | None = None

    def effective_rooms(self, rooms, managed=None):
        selected = self.session_rooms
        if selected is None:
            return rooms
        if managed is None:
            from app.services.automation import automation
            managed = automation.managed_urls()
        return [
            replace(room, enabled=room.url in selected)
            if room.url and not room.is_comment and room.url not in managed
            else room
            for room in rooms
        ]

    def sync_runtime(self, rooms):
        with self._lock:
            if self.is_running():
                if isinstance(self._proc, IntegratedRecorderEngine):
                    self._proc.sync_rooms(rooms)
                return self._update_monitoring(rooms, time.time())
            return self._update_monitoring(rooms, time.time(), add=False)

    def _update_monitoring(self, rooms, at, *, add=True):
        from app.services.identity import room_key
        keys = {room_key(room.url) for room in rooms if room.enabled and room.url and not room.is_comment}
        previous = self._monitoring
        ended = {key: replace(previous[key], ended_at=at) for key in previous.keys() - keys}
        current = {key: previous[key] for key in keys & previous.keys()}
        for key in (keys - previous.keys()) if add else ():
            # 文件名精度为秒；重新监测时，排除与上一轮重叠的同一秒。
            started = at if key in self._latest_rounds else int(at)
            current[key] = MonitoringRound(uuid.uuid4().hex, started)
        self._monitoring = current
        self._run_rooms.update(current)
        self._latest_rounds.update({key: value.id for key, value in current.items()})
        return ended

    def reap_closed_runtime(self):
        if not self.is_running():
            with self._lock:
                if not self.is_running():
                    self._remember_exit()

    def room_snapshot(self) -> list[dict]:
        """合并内置引擎一手状态与兼容 parser 状态。"""
        merged: list[dict] = []
        if isinstance(self._proc, IntegratedRecorderEngine):
            merged.extend(self._proc.room_snapshot())
        parser_rooms = self.parser.room_snapshot()
        if parser_rooms:
            merged.extend(parser_rooms)
        return merged

    _combined_room_snapshot = room_snapshot

    def active_monitoring_keys(self) -> set[str]:
        """当前线程存活且停止事件未置位的房间 room_key 集合（Lane 2 防御式调用）。"""
        proc = self._proc
        if isinstance(proc, IntegratedRecorderEngine):
            return proc.active_monitoring_keys()
        return set()

    def _remember_exit(self):
        """在旧录制轮次资料被替换前，保存已退出时间和可唯一关联的缓存文件。"""
        started = self._start_time
        if started is None or started in self._exit_times or self._proc is None or self._proc.isalive():
            return
        ended = time.time()
        self._exit_times[started] = ended
        from app.services import file_scanner
        from app.services.danmaku.timeline import parse_segment
        from app.services.identity import alias_owners, name_key

        try:
            staging = file_scanner.checked_staging_root()
            owners = alias_owners(self._combined_room_snapshot())
            lower = self._run_lower_bound if self._run_lower_bound is not None else int(started)
            for path, info in file_scanner.iter_files(staging, file_scanner.MEDIA_EXTENSIONS):
                segment = parse_segment(path)
                matches = owners.get(name_key(segment["name"]), set()) if segment else set()
                if len(matches) != 1 or not matches <= self._run_rooms:
                    continue
                if lower <= segment["start_ms"] / 1000 <= ended and info.st_ino:
                    self._exited_files[path] = (file_scanner.file_fingerprint(info), next(iter(matches)))
        except (OSError, ValueError):
            log_bus.emit("无法保存本次录制引擎退出的缓存文件证据，后台将按正常规则复核", source="layout", level="warning")

        if self._requested_stop is self._proc:
            from app.services.recording_sessions import end

            try:
                root = file_scanner.checked_save_root()
                for key in self._run_rooms:
                    end(root, key, stamp=ended * 1000)
            except (OSError, ValueError):
                log_bus.emit("无法登记录制引擎退出时的场次结束时间", source="layout", level="warning")

    def recorded_exit(self, started):
        return self._exit_times.get(started)

    @contextmanager
    def archive_context(self):
        # 快照生成阶段持锁；归档主体（yield）在锁外执行，避免归档 IO 卡住状态锁。
        with self._lock:
            self._remember_exit()
            from app.services.file_scanner import file_fingerprint

            current_files = {}
            for path, (saved, owner) in self._exited_files.items():
                try:
                    actual = file_fingerprint(path.lstat())
                except OSError:
                    continue
                if actual[:2] == saved[:2] and (actual == saved or owner not in self._run_rooms):
                    current_files[path] = actual
            states = self._combined_room_snapshot()
            running = self.is_running()
        try:
            yield running, states, current_files
        finally:
            with self._lock:
                self._exited_files = {path: value for path, value in self._exited_files.items() if path.is_file()}

    def session_revision(self, rooms):
        from app.services.url_config import revision
        running = self.is_running()
        selected = self.session_rooms
        scoped = sorted(selected) if running and selected is not None else None
        content = repr((revision(rooms), running, self._start_time if running else None, scoped))
        return hashlib.sha256(content.encode()).hexdigest()

    # ---------- 状态 ----------
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.isalive()

    def runtime_room_aliases(self):
        with self._lock:
            if isinstance(self._proc, IntegratedRecorderEngine):
                return self._proc.room_aliases()
            return []

    def monitoring_started_at(self, key):
        current = self._monitoring.get(key)
        return current.started_at if current else self._start_time or 0

    def status(self) -> dict:
        proc = self._proc
        running = proc is not None and proc.isalive()
        start_time = self._start_time
        monitoring = self._latest_rounds.copy()
        uptime = None
        if running and start_time:
            uptime = int(time.time() - start_time)
        ffmpeg_pids = proc.active_ffmpeg_pids() if isinstance(proc, IntegratedRecorderEngine) and running else []
        return {
            "running": running,
            "engine_mode": settings.ENGINE_MODE,
            "recorder_exit": self.exit_state(),
            "monitoring_rounds": monitoring if running else {},
            "stop_timeout": settings.STOP_TIMEOUT,
            "pid": proc.pid if proc and running else None,
            "ffmpeg_pids": ffmpeg_pids,
            "start_time": start_time,
            "uptime": uptime,
            "exit_code": self._exit_code,
            "rooms": self._combined_room_snapshot(),
        }

    # ---------- 启动 ----------
    def start(self) -> dict:
        with self._lock:
            if self._closing:
                raise RuntimeError("程序正在退出，不能启动录制")
            if self.is_running():
                if self.stop_requested():
                    raise RuntimeError("录制引擎正在停止，请等待退出后再启动")
                return {"ok": True, "msg": "already running", "pid": self._proc.pid}
            self._remember_exit()

            offline_stub = os.environ.get("DLR_INTEGRATED_OFFLINE_STUB") == "1"
            if not offline_stub:
                ffmpeg = settings.ffmpeg_executable()
                if not ffmpeg or not ffmpeg.is_file():
                    raise FileNotFoundError("未找到内置 FFmpeg 程序，请确认 ffmpeg/ffmpeg.exe 存在")

            from app.services.url_config import load
            rooms = self.effective_rooms(load(settings.URL_CONFIG_INI))
            if not any(room.enabled and room.url and not room.is_comment for room in rooms):
                raise ValueError("房间列表为空，请先在「房间管理」中添加至少一个直播间")

            self._exit_code = None
            from app.services.recording_layout import prepare
            prepare()
            self._manual_stop = False
            self.parser.reset()

            started_at = time.time()
            engine = IntegratedRecorderEngine(on_exit=self._handle_engine_exit)
            engine.start(rooms)
            self._proc = engine

            previous_exit = self.recorded_exit(self._start_time)
            self._run_lower_bound = (
                started_at if previous_exit is not None and int(previous_exit) == int(started_at) else int(started_at)
            )
            self._start_time = started_at
            self._monitoring = {}
            self._run_rooms = set()
            self._update_monitoring(rooms, started_at)
            log_bus.emit(
                f"内置录制引擎已启动（PID {engine.pid}）",
                level="success",
                source="system",
                kind="recorder",
                data={"pid": engine.pid, "engine_mode": settings.ENGINE_MODE},
            )
            return {"ok": True, "pid": engine.pid}

    def _handle_engine_exit(self, code: int) -> None:
        # 锁内仅更新退出状态；日志/回调在锁外触发，由本方法统一复位手动停止标记。
        with self._lock:
            self._exit_code = code
        self._on_exit(code)
        with self._lock:
            self._remember_exit()

    def _on_exit(self, code: int) -> None:
        self._exit_code = code
        if self._manual_stop:
            level, text = "info", f"内置录制引擎已手动停止（退出码 {code}）"
        else:
            level = "success" if code == 0 else "error"
            text = f"内置录制引擎已退出，返回码 {code}"
        log_bus.emit(
            text,
            level=level,
            source="system",
            kind="recorder",
            data={"code": code, "manual_stop": self._manual_stop},
        )

    # ---------- 停止 ----------
    def request_stop(self, *, retry=False):
        """向本次录制引擎发送正常退出信号。"""
        with self._lock:
            if not self.is_running():
                return
            if retry and self.exit_state() != "timed_out":
                raise ValueError("当前没有超时的录制器退出请求")
            if self.stop_requested() and not retry:
                return
            self._requested_stop = self._proc
            self._exit_deadline = time.monotonic() + settings.STOP_TIMEOUT
            self._manual_stop = True
            try:
                if isinstance(self._proc, IntegratedRecorderEngine):
                    self._proc.request_stop()
                else:
                    self._proc.write("\x03")
            except Exception:
                self._exit_deadline = 0
                raise

    def stop_requested(self):
        return self._requested_stop is not None and self._requested_stop is self._proc and self.is_running()

    def exit_state(self):
        if not self.stop_requested():
            return ""
        return "timed_out" if time.monotonic() >= self._exit_deadline else "waiting"

    def stop(self, *, graceful_only: bool = False) -> dict:
        # 锁内只读取 proc 引用并置手动停止标记；锁外再等待/停止子进程，避免在锁内做 IO 与回调。
        with self._lock:
            if not self.is_running():
                return {"ok": True, "msg": "not running"}
            proc = self._proc
            self._manual_stop = True
        log_bus.emit(
            "正在安全停止录制引擎，等待 FFmpeg 收尾……",
            level="warning",
            source="system",
            kind="recorder",
        )
        if isinstance(proc, IntegratedRecorderEngine):
            try:
                result = proc.stop(graceful_only=graceful_only)
            except RuntimeError:
                # H-01：优雅超时不复位 _manual_stop；worker 已在退出，由 _handle_engine_exit 统一收尾。
                raise
            with self._lock:
                self._exit_code = proc.exitstatus
                self._remember_exit()
            return result

        # 兼容单测中注入的模拟进程对象
        try:
            proc.write("\x03")
        except Exception as exc:  # noqa: BLE001
            log_bus.emit(f"发送中断失败: {exc}", level="error", source="system")

        deadline = time.monotonic() + settings.STOP_TIMEOUT
        while time.monotonic() < deadline:
            if not proc.isalive():
                self._exit_code = proc.exitstatus
                return {"ok": True, "exit_code": proc.exitstatus}
            time.sleep(0.5)

        if graceful_only:
            # 同样不复位 _manual_stop。
            raise RuntimeError("等待录像收尾超时，录制器仍在运行；请到实时日志检查并手动停止")

        log_bus.emit("等待优雅退出超时，强制结束进程", level="error", source="system", kind="recorder")
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            proc.kill()
        deadline = time.monotonic() + 3
        while proc.isalive() and time.monotonic() < deadline:
            time.sleep(0.1)
        if proc.isalive():
            proc.kill()
            if proc.isalive():
                raise RuntimeError("录制进程未能退出，请检查进程状态")
        return {"ok": True, "forced": True}

    def shutdown(self) -> dict:
        with self._lock:
            self._closing = True
            return self.stop()


process_manager = ProcessManager()
