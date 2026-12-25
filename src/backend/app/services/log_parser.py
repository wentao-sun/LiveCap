# -*- coding: utf-8 -*-
"""基于正则规则的控制台输出解析与房间状态机。"""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[()][AB0]")
PROGRESS_RE = re.compile(r"循环等待\s*\d+\s*秒|检测直播间中")
SERIAL_RE = re.compile(r"^序号\s*\d+\s*[:：]?\s*")
FAIL_DETAIL_RE = re.compile(
    r"序号(?P<no>\d+).*?网址内容获取失败.*?获取失败的地址是[:：]\s*"
    r"\(\s*'(?P<qa>[^']*)'\s*,\s*'(?P<url>[^']+)'(?:\s*,\s*'(?P<anchor>[^']*)')?\s*\)"
)

MONITORING_FAILURE_RULES = frozenset({
    "content_fail_detail", "content_fail", "fetch_error", "transport_error", "error_burst",
})


@dataclass
class Rule:
    name: str
    pattern: re.Pattern
    level: str
    status: str | None = None


# 顺序即优先级，先匹配先生效
RULES: list[Rule] = [
    Rule("recording", re.compile(r"(?P<room>.+?)\[(?P<qa>.+?)\]\s*正在录制中"), "success", "recording"),
    Rule("record_finished", re.compile(r"(?P<room>.+?)\d{4}-\d{2}-\d{2}.*直播录制完成"), "success", "finished"),
    Rule("waiting", re.compile(r"(?P<room>.+?)\s*等待直播"), "info", "waiting"),
    Rule("live", re.compile(r"(?P<room>.+?)\s*正在直播中"), "info", "live"),
    Rule("removed", re.compile(r"\[(?P<room>.+?)\]已经从录制列表中移除"), "warning", "removed"),
    Rule("commented_exit", re.compile(r"\[(?P<room>.+?)\].*?已被注释"), "warning", "stopped"),
    Rule("storage_error", re.compile(r"No space left on device|磁盘空间不足|磁盘已满|Permission denied|拒绝访问|Error (?:opening|writing).*output|写入文件失败", re.IGNORECASE), "error"),
    Rule("content_fail_detail", FAIL_DETAIL_RE, "error", "error"),
    Rule("content_fail", re.compile(r"序号(?P<no>\d+).*?网址内容获取失败"), "error"),
    Rule("fetch_error", re.compile(r"data fetch error", re.IGNORECASE), "error"),
    Rule("transport_error", re.compile(r"请求直播流失败|ConnectionResetError|ConnectionAbortedError|ProxyError|ReadTimeout|ConnectTimeout|RemoteDisconnected|Connection (?:reset|timed out)", re.IGNORECASE), "error"),
    Rule("error_burst", re.compile(r"瞬时错误太多"), "warning"),
    Rule("error", re.compile(r"错误信息|Error message|FLV下载错误", re.IGNORECASE), "error"),
    Rule("thread_change", re.compile(r"线程数动态改为"), "info"),
    Rule("room_url", re.compile(r"(?:新增|传入)地址[:：]\s*(?P<url>\S+)"), "info"),
]


class LogParser:
    def __init__(self) -> None:
        self.rooms: dict[str, dict] = {}
        self.bound_urls = {}
        self._lock = threading.RLock()

    @staticmethod
    def clean(raw: str) -> str:
        return ANSI_RE.sub("", raw).strip()

    def _update_room(self, name: str, status: str, groups: dict) -> dict | None:
        from app.services.identity import name_key

        display = SERIAL_RE.sub("", name).strip()
        key = name_key(display)
        previous = self.rooms.get(key, {})
        now = time.time()
        state = {
            "name": name,
            "display_name": display,
            "status": status,
            "quality": groups.get("qa") or previous.get("quality"),
            "url": groups.get("url"),
            "confirmed_at": now,
            "state_since": previous.get("state_since", now) if previous.get("status") == status else now,
        }
        if status == "live":
            state["live_checked_at"] = now
        if status in ("live", "waiting", "recording"):
            state["last_live_confirmation_at"] = now
        self.rooms[key] = {**previous, **state}
        return None if previous.get("status") == status else state

    def _mark_invalid(self, groups: dict) -> dict | None:
        from app.services.identity import room_key

        url = groups["url"].strip()
        anchor = re.sub(r"主播\s*[：:]", "", groups.get("anchor") or "").strip()
        display = anchor or url
        now = time.time()
        key = "probe-error:" + room_key(url)
        previous = self.rooms.get(key, {})
        state = {
            "name": f"序号{groups['no']} {display}",
            "confirmed_at": now,
            "display_name": display,
            "status": "error",
            "quality": groups.get("qa") or None,
            "url": url,
            "probe_failures": [*previous.get("probe_failures", [])[-2:], now],
        }
        self.rooms[key] = state
        return None if previous.get("status") == "error" else state

    def feed(self, raw_line: str) -> dict | None:
        with self._lock:
            line = self.clean(raw_line)
            if not line:
                return None
            if PROGRESS_RE.search(line):
                return {"level": "progress", "text": line, "status_change": None}
            for rule in RULES:
                match = rule.pattern.search(line)
                if not match:
                    continue
                groups = match.groupdict()
                if rule.name == "content_fail_detail":
                    change = self._mark_invalid(groups)
                elif (room := groups.get("room")) and rule.status:
                    change = self._update_room(room.strip(), rule.status, groups)
                else:
                    change = None
                return {"level": rule.level, "text": line, "rule": rule.name, "status_change": change}
            return {"level": "info", "text": line, "rule": None, "status_change": None}

    def room_snapshot(self) -> list[dict]:
        with self._lock:
            return [dict(state) for state in self.rooms.values()]

    def reset(self) -> None:
        with self._lock:
            self.rooms.clear()
            self.bound_urls.clear()
