# -*- coding: utf-8 -*-
"""单房间弹幕采集会话：封装客户端回调、断线记录与 JSONL 落盘。"""
from __future__ import annotations

import json
import threading
import time
import uuid
from datetime import datetime

from app.services.danmaku import store
from app.services.danmaku.client import DanmakuClient
from app.services.log_bus import log_bus

STATE_LABELS = {
    "idle": "未启动",
    "connecting": "连接中",
    "connected": "已连接待命",
    "live": "采集中",
    "waiting": "等待开播",
    "reconnecting": "重连中",
    "offline": "已下播",
    "error": "连接失败",
    "stopping": "正在停止",
    "stopped": "已停止",
    "reconnected_waiting": "已重连，等待弹幕",
    "capture_recovered": "采集已恢复",
}


class CaptureStopping(RuntimeError):
    def __init__(self):
        super().__init__("采集线程尚未退出，请稍后重试停止")


class _RoomSession:
    """一个房间的采集会话：客户端 + 落盘句柄。"""

    def __init__(
        self,
        url: str,
        web_rid: str,
        types: list[str],
        alias: str,
        cookie: str = "",
        *,
        client_cls=None,
        client_kwargs: dict | None = None,
        platform: str = "douyin",
        platform_label: str = "抖音直播",
        room_code: str = "",
    ) -> None:
        self.url = url
        self.web_rid = web_rid
        self.platform = platform
        self.platform_label = platform_label
        self.room_code = room_code or web_rid
        self.types = types
        self.alias = alias
        self.mode = None
        factory = client_cls or DanmakuClient
        extra = dict(client_kwargs or {})
        self.client = factory(
            self.room_code,
            on_event=self._on_event,
            on_status=self._on_status,
            wanted_types=set(types),
            alias=alias,
            cookie=cookie,
            **extra,
        )
        self.manager = None
        self._handle = None
        self._date = ""
        self._name = ""
        self._lock = threading.Lock()
        self._closed = False
        self._storage_error = ""
        self._last_received_at = 0.0
        self._last_written_at = 0.0
        self._last_storage_notice = 0.0
        self._scene = None
        self._capture_started = 0
        self._capture_token = uuid.uuid4().hex[:10]
        self._pending_paths = set()
        self._output_path = None
        self._room_id = ""
        self._connection_lock = threading.Lock()
        self._outage = None
        self._stop_alert_key = None
        self._stop_confirmed = False
        self._connected_since = None
        self._reconnected_at = 0.0

    def note_connection(self, status):
        with self._connection_lock:
            if self._closed:
                return
            state = status["state"]
            if state == "error":
                self._connected_since = None
                if self._outage is None:
                    self._outage = {
                        "since": time.monotonic(),
                        "wall": time.time(),
                        "key": "danmaku-connection-" + uuid.uuid4().hex,
                        "reported": False,
                        "failures": 0,
                        "only_silence": True,
                    }
                self._outage["failures"] += 1
                self._outage["only_silence"] &= status.get("error_stage") == "websocket_silence"
                self._outage["frames"] = status.get("frames", 0)
                self._outage["reason"] = status.get("last_error") or "连接中断"
            elif state in ("connected", "live") and self._connected_since is None:
                if self._outage and self._outage["only_silence"] and status.get("frames", 0) <= self._outage["frames"]:
                    return
                self._connected_since = time.monotonic()
                self._reconnected_at = status["connected_at"] if self._outage else 0.0
            elif state in ("connecting", "reconnecting", "waiting", "stopped"):
                self._connected_since = None

    # ---------- 回调 ----------
    def _on_status(self, status: dict) -> None:
        self.note_connection(status)
        if self.manager is not None:
            self.manager._on_status(self, status)

    def _on_event(self, event: dict) -> None:
        with self._lock:
            if self._closed:
                return
            if event.get("type") in self.types:
                self._last_received_at = time.time()
        self._append(event)
        if self.manager is not None:
            self.manager._on_event(self, event)
        if self.mode == "follow" and event.get("type") == "control":
            self.request_stop()

    # ---------- 落盘 ----------
    def _resolve_name(self) -> str:
        if self.client.nickname:
            return self.client.nickname
        if self.alias:
            return self.alias
        return self.web_rid

    def _append(self, event: dict) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                event_time = event.get("platform_at_ms", event.get("ts", time.time() * 1000))
                date_str = datetime.fromtimestamp(event_time / 1000).strftime("%Y-%m-%d")
                name = self._resolve_name()
                from app.services.file_scanner import get_save_root
                from app.services.recording_layout import recording_layout

                stamp = int(event.get("ts", time.time() * 1000))
                if self.client.room_id and self._room_id and self.client.room_id != self._room_id:
                    self._scene = None
                    self._capture_started = 0
                    self._capture_token = uuid.uuid4().hex[:10]
                    self._pending_paths.clear()
                self._room_id = self.client.room_id
                self._capture_started = self._capture_started or stamp
                scene, bound = recording_layout.capture_scene(
                    self.url, name, self.alias, stamp, self._capture_started, self._scene
                )
                path = scene / "弹幕" / f"{date_str}_{self._capture_token}.jsonl"
                if (
                    self._handle is None
                    or date_str != self._date
                    or name != self._name
                    or path != self._output_path
                    or bound
                    and self._pending_paths
                ):
                    self._close_handle()
                    if bound:
                        for pending in list(self._pending_paths):
                            if pending.is_file() and pending.resolve().is_relative_to(get_save_root().resolve()):
                                target = scene / "弹幕" / pending.name
                                if target != pending:
                                    if target.exists():
                                        target = target.with_name(target.stem + "_" + uuid.uuid4().hex[:6] + ".jsonl")
                                    try:
                                        recording_layout.move(pending, target, get_save_root())
                                        if (
                                            pending.parent != target.parent
                                            and not pending.parent.is_junction()
                                            and not pending.parent.parent.is_junction()
                                        ):
                                            try:
                                                pending.parent.rmdir()
                                                pending.parent.parent.rmdir()
                                            except OSError:
                                                pass
                                    except PermissionError:
                                        continue  # 正在读取时保留原数据，下次再迁入。
                            self._pending_paths.discard(pending)
                    else:
                        self._pending_paths.add(path)
                    self._scene, self._output_path = scene, path
                    from app.services.identity import remember

                    remember(self.url, name, self.alias, self.web_rid)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    fresh = not path.exists() or path.stat().st_size == 0
                    self._handle = open(path, "a", encoding="utf-8", newline="\n")
                    self._date, self._name = date_str, name
                    if fresh:
                        self._handle.write(
                            json.dumps(
                                {
                                    "type": "meta",
                                    "platform": self.platform,
                                    "name": name,
                                    "alias": self.alias,
                                    "web_rid": self.web_rid,
                                    "url": self.url,
                                    "types": self.types,
                                    "started_at": int(time.time() * 1000),
                                },
                                ensure_ascii=False,
                            )
                            + "\n"
                        )
                self._handle.write(json.dumps(event, ensure_ascii=False) + "\n")
                self._handle.flush()
                from app.services.archive_inventory import archive_inventory

                archive_inventory.note(path)
                self._last_written_at = time.time()
                if self._storage_error:
                    log_bus.emit(
                        "已确认弹幕重新写入文件",
                        level="success",
                        source="danmaku",
                        kind="danmaku_status",
                        data={"room_url": self.url, "rule": "danmaku_storage_recovered"},
                    )
                    self._last_storage_notice = 0
                self._storage_error = ""
            except (OSError, ValueError, TypeError) as exc:
                self._close_handle()
                # 不把文件内容、Cookie 或完整异常文本写入日志。
                self._storage_error = f"弹幕保存失败（{type(exc).__name__}），请检查保存目录权限和磁盘空间"
                now = time.monotonic()
                if not self._last_storage_notice or now - self._last_storage_notice >= 60:
                    self._last_storage_notice = now
                    log_bus.emit(
                        self._storage_error,
                        level="error",
                        source="danmaku",
                        kind="danmaku_status",
                        data={"web_rid": self.web_rid, "room_url": self.url, "rule": "danmaku_storage_error"},
                    )

    def _close_handle(self) -> None:
        if self._handle is not None:
            try:
                self._handle.close()
            except Exception:  # noqa: BLE001
                pass
            self._handle = None

    def request_stop(self) -> None:
        with self._connection_lock:
            self._closed = True
            if self._outage and self._outage["reported"]:
                self._stop_alert_key = self._outage["key"]
            self._outage = None
        self.client.stop()

    def stop(self, timeout: float = 25) -> None:
        self.request_stop()
        if not self.finish_stop(timeout):
            raise CaptureStopping()

    def finish_stop(self, timeout=0) -> bool:
        if not self.client.join(timeout):
            return False
        with self._lock:
            self._close_handle()
        self._stop_confirmed = True
        return True

    def status(self) -> dict:
        data = self.client.status()
        data["url"] = self.url
        data.setdefault("platform", self.platform)
        data.setdefault("platform_label", self.platform_label)
        data["session_id"] = self._capture_token
        data["mode"] = self.mode
        data["storage_error"] = self._storage_error
        data["last_received_at"] = self._last_received_at
        data["last_written_at"] = self._last_written_at
        if self._closed:
            data["state"] = "stopping"
        elif self._reconnected_at and data["state"] in ("connected", "live"):
            if self._outage is not None:
                data["state"] = "reconnecting"
            else:
                data["state"] = (
                    "capture_recovered" if self._last_written_at >= self._reconnected_at else "reconnected_waiting"
                )
        data["type_labels"] = [store.TYPE_LABELS.get(t, t) for t in self.types]
        data["state_label"] = STATE_LABELS.get(data.get("state", "idle"), data.get("state", ""))
        return data
