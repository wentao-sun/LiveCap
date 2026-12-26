# -*- coding: utf-8 -*-
"""内置一体化录制引擎：按房间调度监测线程并直接管理 FFmpeg 子进程。

设计要点：
- 直接维护每个房间的精确结构化状态（不再经 ConPTY 文本正则推断）；
- 单个房间启用/停用即刻生效（向对应 FFmpeg stdin 发送 'q' 优雅封装尾段）；
- 录像始终写入受控暂存目录并保留原格式（TS 保持 TS，绝不录后转 MP4 或删原文件）；
- FFmpeg 保持独立子进程（CREATE_NO_WINDOW），隔离异常流崩溃与许可证边界。
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from app import settings
from app.recorder_core.ffmpeg_job import protect_child
from app.recorder_core.platforms import (
    DEFAULT_OVERSEAS_HOSTS,
    RecorderSettings,
    StreamProbeResult,
    clean_anchor_name,
    safe_path_component,
    load_recorder_settings,
    probe_stream,
)
from app.services import file_scanner, safe_io
from app.services.identity import room_key
from app.services.log_bus import log_bus
from app.services.url_config import RoomLine

# 批次清单文件名（与归档布局模块约定一致）
BATCH_MANIFEST_NAME = ".batch-manifest.json"


def _safe_path_component(text: str) -> str:
    """路径组件兜底净化：FFmpeg 分段模板中的 `%` 必须转义/替换，标题/目录也可能带 `%`。"""
    return safe_path_component((text or '').replace('%', '_'))

_STORAGE_ERROR_RE = re.compile(
    r"No space left on device|磁盘空间不足|磁盘已满|Permission denied|拒绝访问|"
    r"Error (?:opening|writing).*output|写入文件失败",
    re.IGNORECASE,
)

_MOBILE_UA = (
    "Mozilla/5.0 (Linux; Android 11; SAMSUNG SM-G973U) AppleWebKit/537.36 "
    "(KHTML, like Gecko) SamsungBrowser/14.2 Chrome/87.0.4280.141 Mobile Safari/537.36"
)


@dataclass
class _RoomWorker:
    key: str
    room: RoomLine
    stop_event: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    ffmpeg: subprocess.Popen | None = None
    ffmpeg_lock: threading.Lock = field(default_factory=threading.Lock)
    # 本场本轮是否曾确认开播（H-10：跃迁到离线前才登记场次结束）
    was_live: bool = False
    # 旧线程尚未退出时收到重新启用请求：旧线程退出后延迟重启（M-03）
    pending_restart: bool = False


def build_ffmpeg_command(
    ffmpeg_exe: Path,
    probe: StreamProbeResult,
    output_dir: Path,
    anchor_name: str,
    cfg: RecorderSettings,
) -> tuple[list[str], Path]:
    """构造原样流拷贝（不转码）的 FFmpeg 录制命令与输出路径模板。"""
    source_url = probe.record_url or probe.m3u8_url or probe.flv_url
    if not source_url:
        raise ValueError("缺少可用的直播流地址")

    overseas = any(host in probe.url for host in DEFAULT_OVERSEAS_HOSTS)
    rw_timeout = "50000000" if overseas else "15000000"
    analyzeduration = "40000000" if overseas else "20000000"
    probesize = "20000000" if overseas else "10000000"
    bufsize = "15000k" if overseas else "8000k"
    max_muxing_queue_size = "2048" if overseas else "1024"

    cmd: list[str] = [str(ffmpeg_exe), "-y"]
    if probe.proxy_addr:
        cmd.extend(["-http_proxy", probe.proxy_addr])
    cmd.extend([
        "-v", "verbose",
        "-rw_timeout", rw_timeout,
        "-loglevel", "error",
        "-hide_banner",
        "-user_agent", _MOBILE_UA,
        "-protocol_whitelist", "rtmp,crypto,file,http,https,tcp,tls,udp,rtp,httpproxy",
    ])
    if probe.headers:
        cmd.extend(["-headers", probe.headers])
    cmd.extend([
        "-thread_queue_size", "1024",
        "-analyzeduration", analyzeduration,
        "-probesize", probesize,
        "-fflags", "+discardcorrupt",
        "-re", "-i", source_url,
        "-bufsize", bufsize,
        "-sn", "-dn",
        "-reconnect_delay_max", "60",
        "-reconnect_streamed", "-reconnect_at_eof",
        "-max_muxing_queue_size", max_muxing_queue_size,
        "-correct_ts_overflow", "1",
        "-avoid_negative_ts", "1",
    ])

    now = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    anchor_clean = _safe_path_component(anchor_name)
    title_clean = _safe_path_component(probe.title) if (cfg.filename_by_title and probe.title) else ""
    title_part = f"{title_clean}_" if title_clean else ""
    save_type = cfg.video_save_type.upper()

    # 强制保留原格式，绝不录后转 MP4 或重编码视频流
    if probe.only_audio or any(fmt in save_type for fmt in ("MP3", "M4A")):
        ext = "m4a" if "M4A" in save_type else "mp3"
        suffix = "_%03d" if cfg.split_video_by_time else ""
        target = output_dir / f"{anchor_clean}_{title_part}{now}{suffix}.{ext}"
        if ext == "mp3":
            cmd.extend(["-map", "0:a", "-c:a", "libmp3lame", "-ab", "320k"])
        else:
            cmd.extend(["-map", "0:a", "-c:a", "aac", "-bsf:a", "aac_adtstoasc", "-ab", "320k"])
        if cfg.split_video_by_time:
            # M4A 分段封装为 fMP4（首字节 ftyp，离线 lavfi 实测验证）；
            # 不再使用 mpegts 封装，避免音频流与 TS 容器参数冲突。
            cmd.extend(["-f", "segment", "-segment_time", str(cfg.split_time), "-reset_timestamps", "1"])
            if ext == "m4a":
                cmd.extend(["-segment_format", "m4a"])
        elif ext == "m4a":
            cmd.extend(["-movflags", "+faststart"])
        cmd.append(str(target))
        return cmd, target

    ext, fmt = {
        "FLV": ("flv", "flv"),
        "MKV": ("mkv", "matroska"),
        "MP4": ("mp4", "mp4"),
    }.get(save_type, ("ts", "mpegts"))

    suffix = "_%03d" if cfg.split_video_by_time else ""
    target = output_dir / f"{anchor_clean}_{title_part}{now}{suffix}.{ext}"
    if fmt == "matroska":
        cmd.extend(["-flags", "global_header"])
    cmd.extend(["-map", "0", "-c:v", "copy", "-c:a", "copy"])
    if fmt == "flv":
        cmd.extend(["-bsf:a", "aac_adtstoasc"])
    if cfg.split_video_by_time:
        cmd.extend([
            "-f", "segment",
            "-segment_time", str(cfg.split_time),
            "-segment_format", fmt,
            "-reset_timestamps", "1",
        ])
        if fmt == "mp4":
            cmd.extend(["-movflags", "+frag_keyframe+empty_moov"])
        cmd.append(str(target))
    else:
        cmd.extend(["-f", fmt, str(target)])
    return cmd, target


def _stop_ffmpeg(proc: subprocess.Popen, timeout: float, *, force: bool = True) -> int | None:
    """向 FFmpeg 子进程发送 'q' 优雅封装收尾；可选超时强制结束。"""
    if proc.poll() is not None:
        return proc.returncode
    try:
        if proc.stdin and not getattr(proc.stdin, "closed", False):
            proc.stdin.write(b"q\n")
            proc.stdin.flush()
            proc.stdin.close()
    except (OSError, ValueError):
        pass
    deadline = time.monotonic() + max(0.5, timeout)
    while time.monotonic() < deadline:
        code = proc.poll()
        if code is not None:
            return code
        time.sleep(0.1)
    if not force:
        return None
    try:
        proc.terminate()
        return proc.wait(timeout=3)
    except Exception:
        try:
            proc.kill()
            return proc.wait(timeout=2)
        except Exception:
            return proc.poll()


class IntegratedRecorderEngine:
    """内置一体化录制引擎，直接替代外部 ConPTY DouyinLiveRecorder 进程。"""

    def __init__(
        self,
        *,
        probe_fn: Callable[[str, str | None, RecorderSettings | None], StreamProbeResult] | None = None,
        on_exit: Callable[[int], None] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._probe_fn = probe_fn or probe_stream
        self._on_exit = on_exit
        self._running = False
        self._stop_event = threading.Event()
        self._workers: dict[str, _RoomWorker] = {}
        # 全部仍在运行的 worker（M-03：stop / pids / 监测状态遍历用），按对象 id 索引。
        self._alive_workers: dict[int, _RoomWorker] = {}
        self._force_kill = threading.Event()
        self._states: dict[str, dict] = {}
        self._aliases: dict[str, RoomLine] = {}
        self._semaphore = threading.Semaphore(3)
        self._exit_code: int | None = None
        self._pid: int | None = None
        self._exit_notified = False
        self._stop_threads: list[threading.Thread] = []

    @property
    def pid(self) -> int | None:
        return self._pid if self._running else None

    @property
    def exitstatus(self) -> int | None:
        return self._exit_code

    def isalive(self) -> bool:
        with self._lock:
            if self._running:
                return True
            return any(
                (w.thread is not None and w.thread.is_alive())
                or (w.ffmpeg is not None and w.ffmpeg.poll() is None)
                for w in self._alive_workers.values()
            )

    def active_ffmpeg_pids(self) -> list[int]:
        with self._lock:
            pids: list[int] = []
            for worker in list(self._alive_workers.values()):
                with worker.ffmpeg_lock:
                    if worker.ffmpeg is not None and worker.ffmpeg.poll() is None:
                        pids.append(worker.ffmpeg.pid)
            return pids

    def active_monitoring_keys(self) -> set[str]:
        """线程存活且停止事件未置位的房间 room_key 集合（供 ProcessManager 对外暴露）。"""
        keys: set[str] = set()
        with self._lock:
            for worker in list(self._alive_workers.values()):
                if worker.thread is not None and worker.thread.is_alive() and not worker.stop_event.is_set():
                    keys.add(worker.key)
        return keys

    def room_snapshot(self) -> list[dict]:
        with self._lock:
            return [dict(item) for item in self._states.values()]

    def room_aliases(self) -> list[RoomLine]:
        with self._lock:
            return list(self._aliases.values())

    def start(self, rooms: list[RoomLine]) -> None:
        with self._lock:
            if self.isalive():
                return
            cfg = load_recorder_settings()
            self._semaphore = threading.Semaphore(max(1, cfg.max_request))
            self._stop_event = threading.Event()
            self._workers.clear()
            self._alive_workers.clear()
            self._force_kill.clear()
            self._states.clear()
            self._aliases.clear()
            self._exit_code = None
            self._exit_notified = False
            self._pid = os.getpid()
            self._running = True
            self.sync_rooms(rooms)

    def sync_rooms(self, rooms: list[RoomLine]) -> None:
        """按最新有效监测名单即时启停单个房间线程。"""
        with self._lock:
            if not self._running:
                return
            enabled: dict[str, RoomLine] = {}
            for room in rooms:
                if room.enabled and room.url and not room.is_comment:
                    enabled[room_key(room.url)] = room

            # 停止已移出监测名单的房间
            removed_keys = [key for key in list(self._workers.keys()) if key not in enabled]
            for key in removed_keys:
                worker = self._workers[key]
                worker.pending_restart = False
                worker.stop_event.set()
                self._signal_worker_ffmpeg(worker)
                self._update_state(key, worker.room, "stopped")

            # 为新加入的房间启动独立监测线程，或刷新已有房间配置
            for key, room in enabled.items():
                existing = self._workers.get(key)
                if existing and existing.thread is not None and existing.thread.is_alive():
                    existing.room = room
                    if existing.stop_event.is_set():
                        # 旧线程仍在收尾：不覆盖字典条目，标记延迟重启，待旧线程退出后再拉起
                        existing.pending_restart = True
                    continue
                worker = _RoomWorker(key=key, room=room)
                self._workers[key] = worker
                worker.thread = threading.Thread(
                    target=self._run_room,
                    args=(worker,),
                    name=f"dlr-room-{key[:12]}",
                    daemon=True,
                )
                worker.thread.start()

    def _signal_worker_ffmpeg(self, worker: _RoomWorker) -> None:
        with worker.ffmpeg_lock:
            proc = worker.ffmpeg
            if proc is not None and proc.poll() is None:
                try:
                    if proc.stdin and not getattr(proc.stdin, "closed", False):
                        proc.stdin.write(b"q\n")
                        proc.stdin.flush()
                        proc.stdin.close()
                except (OSError, ValueError):
                    pass

    def request_stop(self) -> None:
        """非阻塞发起全体正常停录，由后台线程等待收尾后标记引擎退出。"""
        with self._lock:
            if not self.isalive():
                return
            self._stop_event.set()
            workers = list(self._alive_workers.values())
            for worker in workers:
                worker.stop_event.set()
                self._signal_worker_ffmpeg(worker)
            watcher = threading.Thread(
                target=self._await_stop_and_finish,
                args=(workers,),
                name="dlr-engine-stop",
                daemon=True,
            )
            self._stop_threads.append(watcher)
            watcher.start()

    def _await_stop_and_finish(self, workers: list[_RoomWorker]) -> None:
        deadline = time.monotonic() + settings.STOP_TIMEOUT
        for worker in workers:
            remaining = max(0.05, deadline - time.monotonic())
            if worker.thread and worker.thread.is_alive():
                worker.thread.join(timeout=remaining)
        with self._lock:
            still_alive = any(
                (w.thread is not None and w.thread.is_alive())
                or (w.ffmpeg is not None and w.ffmpeg.poll() is None)
                for w in workers
            )
        if not still_alive:
            self._finalize_exit(0)

    def stop(self, *, graceful_only: bool = False, timeout: float | None = None) -> dict:
        """同步停止全部房间监测与 FFmpeg 子进程。

        graceful_only=True 超时只抛错、不强杀；worker 继续等待 FFmpeg 自行退出，
        后续非优雅停录（graceful_only=False）才允许升级强杀（H-02）。
        """
        wait_limit = settings.STOP_TIMEOUT if timeout is None else timeout
        with self._lock:
            if not self.isalive():
                self._running = False
                return {"ok": True, "msg": "not running"}
            self._stop_event.set()
            if not graceful_only:
                self._force_kill.set()
            workers = list(self._alive_workers.values())
            for worker in workers:
                worker.stop_event.set()
                self._signal_worker_ffmpeg(worker)

        deadline = time.monotonic() + max(0.5, wait_limit)
        while time.monotonic() < deadline:
            alive = [
                w for w in workers
                if (w.thread is not None and w.thread.is_alive())
                or (w.ffmpeg is not None and w.ffmpeg.poll() is None)
            ]
            if not alive:
                self._finalize_exit(0)
                return {"ok": True, "exit_code": 0}
            time.sleep(0.1)

        if graceful_only:
            # 不复位停止标记、不强杀：worker 保持存活继续等待 proc.poll() 退出。
            raise RuntimeError("等待录像收尾超时，录制引擎仍在运行；请到实时日志检查并手动停止")

        # 超时后逐路强杀残留 FFmpeg 子进程
        for worker in workers:
            with worker.ffmpeg_lock:
                proc = worker.ffmpeg
            if proc is not None and proc.poll() is None:
                _stop_ffmpeg(proc, 0.5, force=True)
        for worker in workers:
            if worker.thread and worker.thread.is_alive():
                worker.thread.join(timeout=2.0)

        self._finalize_exit(0)
        return {"ok": True, "forced": True}

    def _finalize_exit(self, code: int) -> None:
        # 持锁仅更新状态；外部回调（_on_exit）在锁外触发，同一轮运行只回调一次。
        with self._lock:
            self._running = False
            self._exit_code = code
            if self._exit_notified:
                callback = None
            else:
                self._exit_notified = True
                callback = self._on_exit
        if callback is not None:
            try:
                callback(code)
            except Exception:
                pass

    def _update_state(
        self,
        key: str,
        room: RoomLine,
        status: str,
        *,
        display_name: str | None = None,
        quality: str | None = None,
        is_error: bool = False,
        owner: _RoomWorker | None = None,
    ) -> None:
        now = time.time()
        with self._lock:
            # M-03：旧 worker 已被新 worker 替换时，不得再覆写新 worker 的房间状态；
            # 未登记的临时 worker（如单测直调）不拦截。
            if owner is not None:
                existing = self._workers.get(owner.key)
                if existing is not None and existing is not owner:
                    return
            previous = self._states.get(key, {})
            name = display_name or room.anchor_name or previous.get("display_name") or room.url
            if is_error:
                attempts = [*previous.get("probe_failures", ()), now][-3:]
                state = {
                    **previous,
                    "name": name,
                    "display_name": name,
                    "url": room.url,
                    "status": "error" if not previous.get("status") else previous["status"],
                    "probe_failures": attempts,
                    "confirmed_at": previous.get("confirmed_at", now),
                }
                self._states[key] = state
                return

            state = {
                "name": name,
                "display_name": name,
                "status": status,
                "quality": quality or room.quality or previous.get("quality"),
                "url": room.url,
                "confirmed_at": now,
                "state_since": previous.get("state_since", now) if previous.get("status") == status else now,
            }
            if status in ("live", "recording"):
                state["live_checked_at"] = now
                state["last_live_confirmation_at"] = now
            elif status == "waiting":
                state["last_live_confirmation_at"] = now
            elif previous.get("last_live_confirmation_at"):
                state["last_live_confirmation_at"] = previous["last_live_confirmation_at"]
            self._states[key] = state

            if display_name and not room.anchor_name:
                self._aliases[key] = RoomLine(
                    line_no=room.line_no,
                    enabled=room.enabled,
                    quality=room.quality,
                    url=room.url,
                    anchor_name=display_name,
                    is_blank=False,
                    raw=room.raw,
                    is_comment=False,
                )

    def _wait_interruptible(self, worker: _RoomWorker, seconds: float) -> bool:
        """可被房间停止或全局停止即刻唤醒的等待；返回 True 表示应退出。"""
        deadline = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < deadline:
            if self._stop_event.is_set() or worker.stop_event.is_set():
                return True
            time.sleep(min(0.25, max(0.05, deadline - time.monotonic())))
        return self._stop_event.is_set() or worker.stop_event.is_set()

    def _end_session(self, worker: _RoomWorker, room: RoomLine) -> None:
        """H-10：仅在确认由开播跃迁到离线时，用 room_key（非完整 URL）登记场次结束。"""
        try:
            from app.services import recording_sessions

            root = file_scanner.checked_save_root()
            recording_sessions.end(root, worker.key, stamp=int(time.time() * 1000))
        except (OSError, ValueError):
            log_bus.emit(
                f"[{room.anchor_name or room.url}] 场次结束登记失败",
                level="warning",
                source="recorder_core",
                data={"rule": "session_end", "room_url": room.url},
            )

    def _run_room(self, worker: _RoomWorker) -> None:
        key = worker.key
        with self._lock:
            self._alive_workers[id(worker)] = worker
        try:
            while not self._stop_event.is_set() and not worker.stop_event.is_set():
                room = worker.room
                cfg = load_recorder_settings()
                quality = room.quality or cfg.default_quality

                # 离线测试模式（由环境变量显式开启，绝不访问真实直播平台）
                if os.environ.get("DLR_INTEGRATED_OFFLINE_STUB") == "1":
                    self._update_state(key, room, "waiting", display_name=room.anchor_name or "离线模拟主播",
                                       quality=quality, owner=worker)
                    if self._wait_interruptible(worker, 5.0):
                        hold_file = os.environ.get("DLR_OFFLINE_STOP_HOLD_FILE")
                        if hold_file:
                            hold_path = Path(hold_file)
                            hold_deadline = time.monotonic() + 45.0
                            while hold_path.exists() and time.monotonic() < hold_deadline:
                                time.sleep(0.08)
                        break
                    continue

                with self._semaphore:
                    if self._stop_event.is_set() or worker.stop_event.is_set():
                        break
                    probe = self._probe_fn(room.url, quality, cfg)

                if self._stop_event.is_set() or worker.stop_event.is_set():
                    break

                if probe.error or not probe.anchor_name:
                    self._update_state(key, room, "error", quality=quality, is_error=True, owner=worker)
                    log_bus.emit(
                        f"[{room.anchor_name or room.url}] 直播间检测失败：{probe.error or '未获取到房间信息'}",
                        level="warning",
                        source="recorder_core",
                        data={"rule": "content_fail_detail", "room_url": room.url},
                    )
                elif not probe.is_live:
                    # H-10：此前曾确认开播、本轮探测确认离线，才登记场次结束并复位标记。
                    if worker.was_live:
                        self._end_session(worker, room)
                        worker.was_live = False
                    display = room.anchor_name or probe.anchor_name
                    self._update_state(key, room, "waiting", display_name=display, quality=quality, owner=worker)
                    log_bus.emit(
                        f"{display} 等待直播",
                        level="info",
                        source="recorder_core",
                        kind="room_status",
                        data={"name": display, "url": room.url, "status": "waiting"},
                    )
                else:
                    worker.was_live = True
                    display = clean_anchor_name(room.anchor_name or probe.anchor_name, strip_emoji=cfg.clean_emoji)
                    self._update_state(key, room, "live", display_name=display, quality=quality, owner=worker)
                    log_bus.emit(
                        f"{display} 正在直播中",
                        level="info",
                        source="recorder_core",
                        kind="room_status",
                        data={"name": display, "url": room.url, "status": "live"},
                    )
                    if probe.record_url:
                        finished_quickly = self._record_live_stream(worker, room, probe, display, quality, cfg)
                        if self._stop_event.is_set() or worker.stop_event.is_set():
                            break
                        if finished_quickly:
                            # 录制短时间结束后 30 秒内复检一次，防止主播瞬间卡顿漏录
                            if self._wait_interruptible(worker, 30.0):
                                break
                            continue

                jitter = random.randint(-5, 5)
                delay = max(5, cfg.delay_seconds + jitter)
                if self._wait_interruptible(worker, float(delay)):
                    break
        finally:
            with self._lock:
                self._alive_workers.pop(id(worker), None)
                if self._workers.get(key) is worker:
                    if worker.pending_restart and not self._stop_event.is_set():
                        # 旧线程退出后延迟重启：新线程接管同一房间（M-03）。
                        worker.pending_restart = False
                        new_worker = _RoomWorker(key=key, room=worker.room)
                        self._workers[key] = new_worker
                        new_worker.thread = threading.Thread(
                            target=self._run_room,
                            args=(new_worker,),
                            name=f"dlr-room-{key[:12]}",
                            daemon=True,
                        )
                        new_worker.thread.start()
                    else:
                        self._workers.pop(key, None)
                still_alive = any(
                    (w.thread is not None and w.thread.is_alive())
                    or (w.ffmpeg is not None and w.ffmpeg.poll() is None)
                    for w in self._alive_workers.values()
                )
                finished = self._stop_event.is_set() and not still_alive
            if finished:
                self._finalize_exit(0)

    @staticmethod
    def _close_proc_streams(proc: subprocess.Popen) -> None:
        """关闭 stdin/stderr，避免管道阻塞或句柄残留（M-03）。"""
        for stream in (getattr(proc, "stdin", None), getattr(proc, "stderr", None)):
            if stream is None:
                continue
            try:
                stream.close()
            except OSError:
                pass

    @staticmethod
    def _seal_batch(manifest_path: Path) -> None:
        """FFmpeg 退出即封口该批：写入 sealed 标记与封口时刻。"""
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            data["sealed"] = True
            data["sealed_ms"] = int(time.time() * 1000)
            safe_io.atomic_write(manifest_path, json.dumps(data, ensure_ascii=False))
        except OSError:
            pass

    def _record_live_stream(
        self,
        worker: _RoomWorker,
        room: RoomLine,
        probe: StreamProbeResult,
        display_name: str,
        quality: str,
        cfg: RecorderSettings,
    ) -> bool:
        """启动内置 FFmpeg 子进程直录流到受控暂存目录；返回是否短时间内结束。"""
        ffmpeg_exe = settings.ffmpeg_executable()
        if not ffmpeg_exe or not ffmpeg_exe.is_file():
            log_bus.emit(
                "未找到内置 FFmpeg 程序，无法开始录制",
                level="error",
                source="recorder_core",
                data={"rule": "error", "room_url": room.url},
            )
            return False

        manifest_path: Path | None = None
        try:
            staging = file_scanner.checked_staging_root()
            # 每批独立暂存子目录（含 room_key 短哈希），归属不再依赖昵称唯一反推（M-01/M-02）。
            key8 = hashlib.sha256(worker.key.encode()).hexdigest()[:8]
            started = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            batch_dir = (
                staging / _safe_path_component(probe.platform)
                / _safe_path_component(display_name)
                / f"batch_{started}_{key8}"
            )
            batch_dir.mkdir(parents=True, exist_ok=True)
            manifest_path = batch_dir / BATCH_MANIFEST_NAME
            manifest = {
                "version": 1,
                "room_key": worker.key,
                "display_name": display_name,
                "platform": probe.platform,
                "started_ms": int(time.time() * 1000),
                "sealed": False,
            }
            safe_io.atomic_write(manifest_path, json.dumps(manifest, ensure_ascii=False))
            cmd, target = build_ffmpeg_command(ffmpeg_exe, probe, batch_dir, display_name, cfg)
        except Exception as exc:
            log_bus.emit(
                f"[{display_name}] 准备录制暂存目录失败：{exc}",
                level="error",
                source="recorder_core",
                data={"rule": "storage_error", "room_url": room.url},
            )
            return False

        started_at = time.time()
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            log_bus.emit(
                f"[{display_name}] 启动内置 FFmpeg 失败：{exc}",
                level="error",
                source="recorder_core",
                data={"rule": "error", "room_url": room.url},
            )
            return False

        try:
            close_job = protect_child(proc)
        except OSError:
            close_job = None
            if proc.poll() is None:
                log_bus.emit("系统未允许绑定 FFmpeg 作业对象，仍按正常停录流程管理",
                             level="warning", source="recorder_core")
        with worker.ffmpeg_lock:
            worker.ffmpeg = proc

        self._update_state(worker.key, room, "recording", display_name=display_name, quality=quality, owner=worker)
        log_bus.emit(
            f"{display_name}[{quality}] 正在录制中（输出：{target.name}）",
            level="success",
            source="recorder_core",
            kind="room_status",
            data={"name": display_name, "url": room.url, "status": "recording", "quality": quality},
        )

        stderr_thread = threading.Thread(
            target=self._drain_ffmpeg_stderr,
            args=(proc, display_name, room.url),
            name=f"dlr-ffmpeg-err-{proc.pid}",
            daemon=True,
        )
        stderr_thread.start()

        code: int | None = None
        try:
            while proc.poll() is None:
                if self._stop_event.is_set() or worker.stop_event.is_set():
                    if self._force_kill.is_set():
                        # 非优雅停录：允许升级强停。
                        _stop_ffmpeg(proc, 2.0, force=True)
                        break
                    # 优雅停录：先请求收尾；超时不强杀，worker 继续等待 proc.poll() 退出（H-02）。
                    _stop_ffmpeg(proc, settings.STOP_TIMEOUT, force=False)
                    while proc.poll() is None and not self._force_kill.is_set():
                        time.sleep(0.1)
                    if self._force_kill.is_set():
                        _stop_ffmpeg(proc, 2.0, force=True)
                    break
                time.sleep(0.25)
            code = proc.poll()
        finally:
            stderr_thread.join(timeout=2.0)
            self._close_proc_streams(proc)
            if close_job is not None and proc.poll() is not None:
                close_job()
            with worker.ffmpeg_lock:
                worker.ffmpeg = None
            if manifest_path is not None:
                self._seal_batch(manifest_path)

        if self._stop_event.is_set() or worker.stop_event.is_set():
            self._update_state(worker.key, room, "stopped", display_name=display_name, quality=quality, owner=worker)
            log_bus.emit(
                f"[{display_name}] 录制已停止（FFmpeg 退出码 {code}）",
                level="info",
                source="recorder_core",
                data={"room_url": room.url, "code": code},
            )
            return False

        if code == 0:
            self._update_state(worker.key, room, "finished", display_name=display_name, quality=quality, owner=worker)
            log_bus.emit(
                f"{display_name} 直播录制完成",
                level="success",
                source="recorder_core",
                kind="room_status",
                data={"name": display_name, "url": room.url, "status": "finished"},
            )
            return (time.time() - started_at) < 60.0

        # 非正常中断也须退出 recording 状态（便于归档收尾），并触发 30 秒内快速复检避免漏录
        self._update_state(worker.key, room, "finished", display_name=display_name, quality=quality, owner=worker)
        log_bus.emit(
            f"[{display_name}] 直播录制中断（FFmpeg 返回码 {code}）",
            level="warning",
            source="recorder_core",
            data={"rule": "transport_error", "room_url": room.url, "code": code},
        )
        return True

    @staticmethod
    def _drain_ffmpeg_stderr(proc: subprocess.Popen, display_name: str, room_url: str) -> None:
        if not proc.stderr:
            return
        try:
            for raw in iter(proc.stderr.readline, b""):
                text = raw.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                if _STORAGE_ERROR_RE.search(text):
                    log_bus.emit(
                        f"[{display_name}] 录像写入失败：{text}",
                        level="error",
                        source="stdout",
                        data={"rule": "storage_error", "room_url": room_url},
                    )
                else:
                    log_bus.emit(
                        f"[{display_name}] FFmpeg：{text}",
                        level="warning",
                        source="recorder_core",
                        data={"rule": "transport_error", "room_url": room_url},
                    )
        except OSError:
            pass
        finally:
            try:
                proc.stderr.close()
            except OSError:
                pass
