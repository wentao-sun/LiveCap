# -*- coding: utf-8 -*-
"""告警中心子模块：负责告警去重、优先级淘汰、通知冷却、已读与本地持久化。

从 AutomationService 拆出，由 AutomationService 作为门面委托调用，
以降低定时调度与消息中心之间的耦合度。
"""
from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from typing import Callable

from app.services import alert_history


class AlertCenter:
    """线程安全的本机告警队列与本地严重告警历史管理器。"""

    def __init__(
        self,
        *,
        lock: threading.RLock,
        history_location,
        get_alerts_enabled: Callable[[], bool],
        emit_log: Callable[..., None],
        notify: Callable[[str, str], None],
    ) -> None:
        self._lock = lock
        self._history_location = history_location
        self._get_alerts_enabled = get_alerts_enabled
        self._emit_log = emit_log
        self._notify = notify
        self._alerts: deque[dict] = deque(maxlen=alert_history.MAX_ALERTS)
        self._history_path = None
        self._history_dirty = False
        self._history_error = ""
        self._notification_cooldown: dict[str, float] = {}

    def alert(
        self,
        key: str,
        title: str,
        message: str,
        level: str = "warning",
        *,
        recording_path=None,
        room_url=None,
        notification_key=None,
        repeat: bool = True,
        category=None,
        stage=None,
        impact=None,
        reason=None,
        exit_code=None,
        occurrences: int = 1,
        occurred_at=None,
        last_growth_at=None,
    ) -> bool:
        with self._lock:
            now = time.time()
            event_time = now if occurred_at is None else occurred_at
            if spec := alert_history.TITLES.get(key.split(":", 1)[0]):
                category, stage = category or spec[1], stage or spec[2]
            context = {
                name: value
                for name, value in (
                    ("category", category),
                    ("stage", stage),
                    ("impact", impact),
                    ("reason", reason),
                    ("exit_code", exit_code),
                )
                if value is not None
            }
            if room_url:
                public = alert_history.public_room_url(room_url)
                if not public:
                    context["room_ref"] = alert_history.room_reference(room_url)
                room_url = public
            if key.startswith("diagnostic:stdout:"):
                context["last_growth_at"] = last_growth_at
            existing = next((a for a in self._alerts if a.get("key") == key and not a.get("resolved")), None)
            if existing:
                if repeat:
                    existing.update(
                        message=message,
                        last_ts=max(existing["last_ts"], event_time),
                        occurrences=min(1_000_000_000, existing["occurrences"] + occurrences),
                    )
                elif existing["message"] != message:
                    existing.update(message=message, last_ts=max(existing["last_ts"], event_time))
                existing.pop("restored", None)
                if context:
                    existing.update(context)
                if existing["level"] == "error":
                    self._history_dirty = True
                return True

            event = {
                "id": uuid.uuid4().hex,
                "key": key,
                "ts": event_time,
                "last_ts": event_time,
                "title": title,
                "message": message,
                "level": level,
                "read": False,
                "occurrences": min(1_000_000_000, occurrences),
                "resolved": False,
                **context,
            }
            if recording_path:
                event["recording_path"] = recording_path
            if room_url:
                event["room_url"] = room_url

            enabled = self._get_alerts_enabled()
            notice_group = notification_key or (key if level == "warning" else None)
            if notice_group:
                last_notice = self._notification_cooldown.get(notice_group)
                enabled = enabled and (last_notice is None or now - last_notice >= 300)
                if enabled:
                    self._notification_cooldown[notice_group] = now
                if len(self._notification_cooldown) > 500:
                    self._notification_cooldown = {
                        k: v for k, v in self._notification_cooldown.items() if now - v < 300
                    }
            event["initial_notice"] = enabled

            if len(self._alerts) == self._alerts.maxlen:
                retired = next((item for item in self._alerts if item["resolved"] and item["read"]), None)
                if retired is None:
                    retired = next((item for item in self._alerts if item["resolved"] or item["level"] == "info"), None)
                if retired is None and level != "info":
                    retired = next((item for item in self._alerts if item["level"] != "error"), None)
                if retired is not None:
                    self._alerts.remove(retired)
                    if retired["level"] == "error":
                        self._history_dirty = True
                elif level != "error":
                    # 仍待处理的严重故障优先占用消息历史。
                    self._emit_log(
                        message,
                        level=level,
                        source="automation",
                        kind="alert",
                        data={**event, "notify": False},
                    )
                    return False

            self._alerts.append(event)
            if level == "error":
                self._history_dirty = True
                self.flush_history()

        self._emit_log(
            message,
            level=level,
            source="automation",
            kind="alert",
            data={**event, "notify": enabled},
        )
        if enabled:
            self._notify(title, message)
        return True

    def update_message(self, key: str, message: str) -> None:
        with self._lock:
            for event in self._alerts:
                if event.get("key") == key and not event.get("resolved") and event["message"] != message:
                    event.update(message=message, last_ts=time.time())
                    if event["level"] == "error":
                        self._history_dirty = True

    def resolve(self, key: str, *, recovery=None, message=None, resolution=None) -> None:
        event_data = None
        with self._lock:
            for event in self._alerts:
                if event.get("key") == key and not event.get("resolved"):
                    event.update(resolved=True, last_ts=time.time())
                    if resolution is not None:
                        event["resolution"] = resolution
                    if message is not None:
                        event.update(message=message, last_ts=time.time())
                    if event["level"] == "error":
                        self._history_dirty = True
                        self.flush_history()
                    if recovery:
                        title, detail = recovery
                        event_data = {
                            **event,
                            "title": title,
                            "message": detail,
                            "level": "success",
                            "notify": self._get_alerts_enabled() and event.get("initial_notice", True),
                        }
        if event_data:
            self._emit_log(
                event_data["message"],
                level="success",
                source="automation",
                kind="alert",
                data=event_data,
            )
            if event_data["notify"]:
                self._notify(event_data["title"], event_data["message"])

    def mark_read(self, alert_id=None) -> None:
        with self._lock:
            matches = [item for item in self._alerts if alert_id is None or item["id"] == alert_id]
            if alert_id is not None and not matches:
                raise ValueError("消息已不存在，请刷新")
            for item in matches:
                if not item["read"]:
                    item["read"] = True
                    if item["level"] == "error":
                        self._history_dirty = True
            self.flush_history()

    def restore_history(self) -> None:
        if self._history_location is None or self._history_path is not None:
            return
        path = self._history_location() if callable(self._history_location) else self._history_location
        try:
            previous = alert_history.load(path)
        except (OSError, ValueError):
            self._history_error = "严重告警历史无法读取，原记录已保留。本次告警仍显示在消息中心。"
            return
        self._history_path = path
        ongoing = {row["key"] for row in self._alerts if not row["resolved"]}
        retained = [row for row in previous if row["resolved"] or row["key"] not in ongoing]
        self._alerts = deque([*retained, *self._alerts], maxlen=alert_history.MAX_ALERTS)
        self.flush_history()

    def flush_history(self) -> None:
        if not self._history_path or not self._history_dirty:
            return
        try:
            alert_history.save(self._history_path, self._alerts)
        except (OSError, ValueError):
            self._history_error = "严重告警暂时无法写入本地历史，请检查程序目录和磁盘。"
        else:
            self._history_dirty = False
            self._history_error = ""
