# -*- coding: utf-8 -*-
"""Twitch 直播间弹幕采集适配器（匿名只读 IRC over WebSocket）。"""
from __future__ import annotations

import random
import re

from app.services.danmaku.base import BaseDanmakuClient, RoomIdMissing, USER_AGENT

TWITCH_IRC_WSS = "wss://irc-ws.chat.twitch.tv:443"
_DIGITS_RE = re.compile(r"^\d+$")
_IRC_UNESCAPE_MAP = {
    r"\:": ";",
    r"\s": " ",
    r"\\": "\\",
    r"\r": "\r",
    r"\n": "\n",
}
_IRC_UNESCAPE_RE = re.compile(r"\\[:s\\rn]")


def _unescape_tag(value: str) -> str:
    return _IRC_UNESCAPE_RE.sub(lambda m: _IRC_UNESCAPE_MAP[m.group(0)], value)


def parse_irc_line(line: str) -> dict | None:
    """解析单条 Twitch IRCv3 消息行，提取 tags / prefix / command / params / trailing。"""
    text = line.strip("\r\n")
    if not text:
        return None
    idx = 0
    tags: dict[str, str] = {}
    if text.startswith("@"):
        space = text.find(" ")
        if space == -1:
            return None
        raw_tags = text[1:space]
        for pair in raw_tags.split(";"):
            if "=" in pair:
                k, v = pair.split("=", 1)
                tags[k] = _unescape_tag(v)
            elif pair:
                tags[pair] = ""
        idx = space + 1

    prefix = ""
    if idx < len(text) and text[idx] == ":":
        space = text.find(" ", idx)
        if space == -1:
            return None
        prefix = text[idx + 1 : space]
        idx = space + 1

    rest = text[idx:]
    trailing = ""
    if " :" in rest:
        head, trailing = rest.split(" :", 1)
    elif rest.startswith(":"):
        head, trailing = "", rest[1:]
    else:
        head = rest

    parts = [p for p in head.split(" ") if p]
    if not parts:
        return None
    return {
        "tags": tags,
        "prefix": prefix,
        "command": parts[0].upper(),
        "params": parts[1:],
        "trailing": trailing,
    }


class TwitchDanmakuClient(BaseDanmakuClient):
    """Twitch 弹幕采集器（匿名 justinfan 只读连接，自动复用 config.ini 代理）。"""

    platform = "twitch"
    platform_label = "Twitch"
    heartbeat_seconds = 45.0

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._channel = ""
        self._numeric_room_id = ""

    def _resolve_room(self) -> None:
        channel = (self.room_code or "").strip().lower()
        if not channel:
            raise RoomIdMissing("无法从链接识别 Twitch 频道名")
        self._channel = channel
        # 数字房号与频道 login 分离：重连时保留已解析到的数字房号，避免会话被切分。
        if not self.room_id:
            self.room_id = self._numeric_room_id or channel
        if not self.nickname:
            self.nickname = channel
        self._emit_status()

    def _build_ws_connection(self) -> tuple[str, dict[str, str]]:
        return TWITCH_IRC_WSS, {"User-Agent": USER_AGENT}

    def _on_ws_open(self, ws) -> None:
        nick = f"justinfan{random.randint(10000, 99999)}"
        ws.send("CAP REQ :twitch.tv/tags twitch.tv/commands")
        ws.send("PASS SCHMOOPIIE")
        ws.send(f"NICK {nick}")
        ws.send(f"JOIN #{self._channel or self.room_code.lower()}")

    def _send_heartbeat(self, ws) -> None:
        ws.send("PING :tmi.twitch.tv")

    def _on_ws_message(self, ws, message) -> None:
        if isinstance(message, (bytes, bytearray)):
            raw_text = bytes(message).decode("utf-8", errors="replace")
        elif isinstance(message, str):
            raw_text = message
        else:
            return

        has_data = False
        for line in raw_text.splitlines():
            parsed = parse_irc_line(line)
            if not parsed:
                continue
            cmd = parsed["command"]
            if cmd == "PING":
                token = parsed["trailing"] or "tmi.twitch.tv"
                try:
                    ws.send(f"PONG :{token}")
                except Exception:  # noqa: BLE001
                    pass
                self._mark_transport_alive(ws)
                continue
            if cmd == "PONG":
                self._mark_transport_alive(ws)
                continue
            if cmd == "ROOMSTATE":
                room_id = parsed["tags"].get("room-id")
                if room_id:
                    self._numeric_room_id = self.room_id = room_id
                self._mark_transport_alive(ws)
                continue
            if cmd in ("PRIVMSG", "USERNOTICE"):
                has_data = True
                event = self._parse_irc_event(parsed)
                if event:
                    self._emit_event(event)
        if has_data:
            self._mark_frame_received(ws)

    def _parse_irc_event(self, parsed: dict) -> dict | None:
        tags = parsed["tags"]
        cmd = parsed["command"]
        raw_ts = tags.get("tmi-sent-ts", "")
        platform_ms = int(raw_ts) if _DIGITS_RE.match(raw_ts) else None
        msg_id = tags.get("id", "")
        uid = tags.get("user-id", "")
        user = tags.get("display-name") or (parsed["prefix"].split("!", 1)[0] if parsed["prefix"] else "")

        if cmd == "PRIVMSG":
            base = self._make_base_event(message_id=msg_id, platform_time_raw=platform_ms, accept_platform_ms=True)
            self._mark_verified_chat(base.get("platform_at_ms"))
            content = parsed["trailing"].strip()
            if not content:
                return None
            bits_raw = tags.get("bits", "")
            bits = int(bits_raw) if _DIGITS_RE.match(bits_raw) else 0
            if bits > 0 and "gift" in self.wanted and "chat" not in self.wanted:
                return self._build_event("gift", base=base, uid=uid, user=user, content=f"Bits ×{bits}: {content}", count=bits)
            return self._build_event(
                "chat", base=base, uid=uid, user=user, content=f"[Bits ×{bits}] {content}" if bits > 0 else content
            )

        if cmd == "USERNOTICE":
            msg_type = tags.get("msg-id", "")
            if msg_type in ("sub", "resub", "subgift", "submysterygift", "anonsubgift"):
                etype = "gift" if "gift" in msg_type and "gift" in self.wanted else "fansclub"
                text = f"{tags.get('system-msg', '').strip()} {parsed['trailing'].strip()}".strip() or f"订阅事件 ({msg_type})"
                return self._build_event(etype, message_id=msg_id, platform_time_raw=platform_ms, uid=uid, user=user, content=text)

        return None
