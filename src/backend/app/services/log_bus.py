# -*- coding: utf-8 -*-
"""线程安全的日志/状态事件总线。

进程 stdout 读取线程与日志文件 tail 协程都通过它发布事件；
WebSocket 端点通过订阅 asyncio.Queue 接收事件。
"""
from __future__ import annotations

import asyncio
import re
import time
import threading
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field

from app import settings


@dataclass
class LogEvent:
    seq: int
    ts: float
    kind: str  # log | room_status | recorder
    level: str  # info | success | warning | error | progress
    text: str
    source: str = ""  # stdout | streamget | playurl | system
    data: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        result = asdict(self)
        result["time"] = time.strftime("%H:%M:%S", time.localtime(self.ts))
        return result


_FINGER_RE = re.compile(r"\s+")
_CRITICAL_RULES = frozenset({"storage_error", "danmaku_storage_error", "danmaku_storage_recovered"})


def is_alert_event(kind, data):
    return (data.get("rule") in _CRITICAL_RULES
            or kind == "recorder" and ("pid" in data or "code" in data))


def _fingerprint(text: str) -> str:
    # 取归一化文本尾部，剔除时间戳与格式差异，用于跨通道去重
    return _FINGER_RE.sub("", text)[-80:]


class LogBus:
    def __init__(self) -> None:
        self.server_id = uuid.uuid4().hex
        self._history: deque[LogEvent] = deque(
            maxlen=settings.LOG_BUFFER_SIZE
        )
        self._subscribers: set[asyncio.Queue] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._seq = 0
        self._lock = threading.RLock()
        self._pending = deque(maxlen=settings.LOG_BUFFER_SIZE)
        self._drain_scheduled = False
        self._recent_fingerprints: deque[str] = deque(maxlen=200)
        self._alert_events: deque[LogEvent] = deque(maxlen=512)
        self._alert_overflow = 0

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def _build_event(self, **kwargs) -> LogEvent:
        self._seq += 1
        return LogEvent(seq=self._seq, ts=time.time(), **kwargs)

    def emit(
        self,
        text: str,
        level: str = "info",
        source: str = "stdout",
        kind: str = "log",
        data: dict | None = None,
    ) -> None:
        """同步发布入口，可从任意线程调用。"""
        with self._lock:
            event_data = data or {}
            critical = is_alert_event(kind, event_data)
            if kind == "log" and not critical:
                fp = _fingerprint(text)
                if fp in self._recent_fingerprints:
                    return
                self._recent_fingerprints.append(fp)
            event = self._build_event(
                kind=kind, level=level, text=text, source=source, data=event_data
            )
            self._history.append(event)
            if critical:
                self._queue_alert(event)
            if self._loop is not None and self._loop.is_running():
                self._pending.append(event)
                if not self._drain_scheduled:
                    self._drain_scheduled = True
                    try:
                        self._loop.call_soon_threadsafe(self._drain)
                    except RuntimeError:
                        self._drain_scheduled = False

    def _queue_alert(self, event):
        # 同一写入错误连续重复时合并。启动、退出等边界事件仍按原顺序保留。
        if self._alert_events and event.data.get("rule") in ("storage_error", "danmaku_storage_error"):
            previous = self._alert_events[-1]
            if (previous.kind == event.kind and previous.source == event.source and previous.text == event.text
                    and {key: value for key, value in previous.data.items() if key != "occurrences"} == event.data):
                previous.data = {**event.data, "occurrences": previous.data.get("occurrences", 1) + 1}
                previous.ts = event.ts
                return
        if len(self._alert_events) == self._alert_events.maxlen:
            self._alert_overflow += 1
        self._alert_events.append(LogEvent(event.seq, event.ts, event.kind, event.level,
                                           event.text, event.source, dict(event.data)))

    def take_alert_events(self):
        """独立消费关键事件；弹幕与普通日志不会占用此队列。"""
        with self._lock:
            events = list(self._alert_events)
            overflow = self._alert_overflow
            self._alert_events.clear()
            self._alert_overflow = 0
        return events, overflow

    def _drain(self) -> None:
        with self._lock:
            pending = list(self._pending)
            self._pending.clear()
            self._drain_scheduled = False
            subscribers = list(self._subscribers)
        for event in pending:
            for queue in subscribers:
                if queue.full():
                    queue.get_nowait()
                queue.put_nowait(event)

    def subscribe_with_history(self, limit: int = 200):
        with self._lock:
            queue = self.subscribe()
            return queue, self.snapshot_history(limit), self._seq

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=200)
        with self._lock:
            self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        with self._lock:
            self._subscribers.discard(queue)

    def snapshot_history(self, limit: int | None = None) -> list[dict]:
        with self._lock:
            items = list(self._history)
        if limit is not None:
            items = items[-limit:]
        return [e.to_dict() for e in items]


log_bus = LogBus()
