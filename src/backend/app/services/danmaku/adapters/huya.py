# -*- coding: utf-8 -*-
"""虎牙直播间弹幕采集适配器（WebSocket + 轻量 Tars/JCE 二进制编解码）。"""
from __future__ import annotations

import re
import struct
import zlib
from typing import Any

import websocket

from app.services.danmaku.base import BaseDanmakuClient, RoomIdMissing, USER_AGENT

HUYA_WSS_URL = "wss://cdnws.api.huya.com/"

# Tars(JCE) 类型码常量
TARS_INT1 = 0
TARS_INT2 = 1
TARS_INT4 = 2
TARS_INT8 = 3
TARS_FLOAT = 4
TARS_DOUBLE = 5
TARS_STRING1 = 6
TARS_STRING4 = 7
TARS_MAP = 8
TARS_LIST = 9
TARS_STRUCT_BEGIN = 10
TARS_STRUCT_END = 11
TARS_ZERO = 12
TARS_SIMPLE_LIST = 13

# 虎牙 WebSocket 命令与业务 URI
CMD_PUSH_MESSAGE = 7
CMD_REGISTER_GROUP = 16
CMD_REGISTER_GROUP_RSP = 17
CMD_HEARTBEAT = 5
CMD_HEARTBEAT_ACK = 6
CMD_REGISTER_GROUP_RSP_V2 = 21
CMD_PUSH_MESSAGE_V2 = 22

URI_CHAT = 1400
URI_VIP_ENTER = 6110
URI_GIFT = 6501
URI_ATTENDEE = 8006

_LUID_PATTERNS = (
    re.compile(r'"lPresenterUid"\s*:\s*(\d+)'),
    re.compile(r'"lUid"\s*:\s*(\d+)'),
    re.compile(r'"ayyuid"\s*:\s*"?(\d+)"?'),
    re.compile(r'"yyid"\s*:\s*"?(\d+)"?'),
)
_NICK_PATTERNS = (
    re.compile(r'"sNick"\s*:\s*"([^"\\]{1,60})"'),
    re.compile(r'"sNickName"\s*:\s*"([^"\\]{1,60})"'),
)


class TarsWriter:
    """极简 Tars(JCE) 二进制写入器，用于构造虎牙入房与心跳帧。"""

    def __init__(self) -> None:
        self._buf = bytearray()

    def _write_head(self, tag: int, ttype: int) -> None:
        if tag < 15:
            self._buf.append((tag << 4) | ttype)
        else:
            self._buf.append(0xF0 | ttype)
            self._buf.append(tag & 0xFF)

    def write_int(self, tag: int, value: int) -> None:
        if value == 0:
            self._write_head(tag, TARS_ZERO)
        elif -128 <= value <= 127:
            self._write_head(tag, TARS_INT1)
            self._buf.extend(struct.pack(">b", value))
        elif -32768 <= value <= 32767:
            self._write_head(tag, TARS_INT2)
            self._buf.extend(struct.pack(">h", value))
        elif -2147483648 <= value <= 2147483647:
            self._write_head(tag, TARS_INT4)
            self._buf.extend(struct.pack(">i", value))
        else:
            self._write_head(tag, TARS_INT8)
            self._buf.extend(struct.pack(">q", value))

    def write_string(self, tag: int, text: str) -> None:
        raw = text.encode("utf-8")
        if len(raw) <= 255:
            self._write_head(tag, TARS_STRING1)
            self._buf.append(len(raw))
        else:
            self._write_head(tag, TARS_STRING4)
            self._buf.extend(struct.pack(">I", len(raw)))
        self._buf.extend(raw)

    def write_bytes(self, tag: int, raw: bytes) -> None:
        self._write_head(tag, TARS_SIMPLE_LIST)
        self._write_head(0, TARS_INT1)
        self.write_int(0, len(raw))
        self._buf.extend(raw)

    def write_string_list(self, tag: int, items: list[str]) -> None:
        self._write_head(tag, TARS_LIST)
        self.write_int(0, len(items))
        for item in items:
            self.write_string(0, item)

    def to_bytes(self) -> bytes:
        return bytes(self._buf)


_TARS_SCALAR_FMTS: dict[int, tuple[str, int]] = {
    TARS_INT1: (">b", 1),
    TARS_INT2: (">h", 2),
    TARS_INT4: (">i", 4),
    TARS_INT8: (">q", 8),
    TARS_FLOAT: (">f", 4),
    TARS_DOUBLE: (">d", 8),
}


class TarsReader:
    """极简 Tars(JCE) 二进制读取器，将任意结构体按 tag 转为字典。"""

    def __init__(self, data: bytes) -> None:
        self._data, self._pos, self._len = data, 0, len(data)

    def _read_head(self) -> tuple[int, int]:
        if self._pos >= self._len:
            raise EOFError("Tars 数据提前结束")
        byte = self._data[self._pos]
        self._pos += 1
        tag, ttype = (byte >> 4) & 0x0F, byte & 0x0F
        if tag == 15:
            tag = self._read_raw(1)[0]
        return tag, ttype

    def _read_raw(self, size: int) -> bytes:
        if size < 0 or self._pos + size > self._len:
            raise EOFError("Tars 字节长度越界")
        chunk = self._data[self._pos : self._pos + size]
        self._pos += size
        return chunk

    def _read_len(self) -> int:
        return max(0, int(self._read_value(self._read_head()[1])))

    def _read_value(self, ttype: int) -> Any:
        if ttype == TARS_ZERO:
            return 0
        if (spec := _TARS_SCALAR_FMTS.get(ttype)) is not None:
            return struct.unpack(spec[0], self._read_raw(spec[1]))[0]
        if ttype == TARS_STRING1:
            return self._read_raw(self._read_raw(1)[0]).decode("utf-8", errors="replace")
        if ttype == TARS_STRING4:
            return self._read_raw(struct.unpack(">I", self._read_raw(4))[0]).decode("utf-8", errors="replace")
        if ttype == TARS_SIMPLE_LIST:
            self._read_head()
            return self._read_raw(self._read_len())
        if ttype == TARS_LIST:
            return [self._read_value(self._read_head()[1]) for _ in range(self._read_len())]
        if ttype == TARS_MAP:
            return {self._read_value(self._read_head()[1]): self._read_value(self._read_head()[1]) for _ in range(self._read_len())}
        if ttype == TARS_STRUCT_BEGIN:
            return self.read_struct(stop_on_end=True)
        if ttype == TARS_STRUCT_END:
            return None
        raise ValueError(f"未知 Tars 类型码: {ttype}")

    def read_struct(self, *, stop_on_end: bool = False) -> dict[int, Any]:
        fields: dict[int, Any] = {}
        while self._pos < self._len:
            tag, ttype = self._read_head()
            if ttype == TARS_STRUCT_END:
                if stop_on_end:
                    break
                continue
            fields[tag] = self._read_value(ttype)
        return fields


def decode_tars_struct(data: bytes) -> dict[int, Any]:
    """将扁平 Tars 结构体字节流解码为 {tag: value} 字典。"""
    return TarsReader(data).read_struct(stop_on_end=False)


def build_register_group_frame(luid: int) -> bytes:
    """构造虎牙 WSRegisterGroup 入房订阅帧（订阅 live 与 chat 频道）。"""
    req = TarsWriter()
    req.write_string_list(0, [f"live:{luid}", f"chat:{luid}"])
    req.write_string(1, "")

    cmd = TarsWriter()
    cmd.write_int(0, CMD_REGISTER_GROUP)
    cmd.write_bytes(1, req.to_bytes())
    return cmd.to_bytes()


def build_heartbeat_frame() -> bytes:
    """构造虎牙 WebSocket 心跳帧（iCmdType=5）。"""
    cmd = TarsWriter()
    cmd.write_int(0, CMD_HEARTBEAT)
    cmd.write_bytes(1, b"")
    return cmd.to_bytes()


def _maybe_decompress(raw: bytes) -> bytes:
    if len(raw) >= 2 and raw[0] == 0x78 and raw[1] in (0x01, 0x5E, 0x9C, 0xDA):
        try:
            return zlib.decompress(raw)
        except zlib.error:
            return raw
    return raw


class HuyaDanmakuClient(BaseDanmakuClient):
    """虎牙直播间弹幕采集器（无需登录即可接收聊天弹幕、礼物与人气）。"""

    platform = "huya"
    platform_label = "虎牙直播"
    heartbeat_seconds = 55.0

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._luid = 0

    def _reset_attempt_state(self) -> None:
        self._luid = 0

    def _resolve_room(self) -> None:
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1"
            ),
            "Referer": "https://m.huya.com/",
        }
        proxies = self._http_proxies()
        html = ""
        for target_url in (f"https://m.huya.com/{self.room_code}", f"https://www.huya.com/{self.room_code}"):
            try:
                resp = self.session.get(target_url, headers=headers, proxies=proxies, timeout=15)
                if resp.ok and resp.text:
                    html = resp.text
                    luid = self._extract_luid(html)
                    if luid:
                        self._luid = luid
                        self.room_id = str(luid)
                        nick = self._extract_nickname(html)
                        if nick:
                            self.nickname = nick
                        break
            except Exception:  # noqa: BLE001
                continue

        if not self._luid:
            raise RoomIdMissing("未能从虎牙直播间解析出主播通道标识（lPresenterUid）")
        self._emit_status()

    @staticmethod
    def _extract_luid(html: str) -> int:
        for pattern in _LUID_PATTERNS:
            for match in pattern.finditer(html):
                value = int(match.group(1))
                if value > 0:
                    return value
        return 0

    @staticmethod
    def _extract_nickname(html: str) -> str:
        for pattern in _NICK_PATTERNS:
            match = pattern.search(html)
            if match:
                return match.group(1).strip()
        return ""

    def _build_ws_connection(self) -> tuple[str, dict[str, str]]:
        return HUYA_WSS_URL, {"User-Agent": USER_AGENT, "Origin": "https://www.huya.com"}

    def _on_ws_open(self, ws) -> None:
        ws.send(build_register_group_frame(self._luid), websocket.ABNF.OPCODE_BINARY)

    def _send_heartbeat(self, ws) -> None:
        ws.send(build_heartbeat_frame(), websocket.ABNF.OPCODE_BINARY)

    def _on_ws_message(self, ws, message) -> None:
        if not isinstance(message, (bytes, bytearray)):
            return
        try:
            command = decode_tars_struct(bytes(message))
        except Exception:  # noqa: BLE001
            return

        cmd_type = int(command.get(0) or 0)
        v_data = command.get(1)
        if cmd_type in (CMD_HEARTBEAT, CMD_REGISTER_GROUP_RSP, CMD_HEARTBEAT_ACK, CMD_REGISTER_GROUP_RSP_V2):
            self._mark_transport_alive(ws)
            return
        if not isinstance(v_data, (bytes, bytearray)):
            return

        items: list[tuple[int, bytes, int]] = []
        if cmd_type == CMD_PUSH_MESSAGE:
            push = decode_tars_struct(bytes(v_data))
            uri = int(push.get(1) or 0)
            body = push.get(2)
            msg_id = int(push.get(4) or 0)
            if isinstance(body, (bytes, bytearray)):
                items.append((uri, _maybe_decompress(bytes(body)), msg_id))
        elif cmd_type == CMD_PUSH_MESSAGE_V2:
            push_v2 = decode_tars_struct(bytes(v_data))
            for item in push_v2.get(1) or []:
                if not isinstance(item, dict):
                    continue
                uri = int(item.get(0) or 0)
                body = item.get(1)
                msg_id = int(item.get(2) or 0)
                if isinstance(body, (bytes, bytearray)):
                    items.append((uri, _maybe_decompress(bytes(body)), msg_id))

        if not items:
            return
        self._mark_frame_received(ws)
        for uri, body, msg_id in items:
            event = self._parse_push_item(uri, body, msg_id)
            if event:
                self._emit_event(event)

    def _parse_push_item(self, uri: int, body: bytes, msg_id: int = 0) -> dict | None:
        try:
            fields = decode_tars_struct(body)
        except Exception:  # noqa: BLE001
            return None
        mid = str(msg_id) if msg_id else ""

        if uri == URI_CHAT:
            content = str(fields.get(3) or "").strip()
            if not content:
                return None
            user_info = fields.get(0) if isinstance(fields.get(0), dict) else {}
            return self._build_event(
                "chat", message_id=mid, uid=str(user_info.get(0) or ""), user=str(user_info.get(2) or ""), content=content
            )

        if uri == URI_GIFT:
            gift_id = int(fields.get(0) or 0)
            return self._build_event(
                "gift",
                message_id=mid,
                uid=str(fields.get(7) or ""),
                user=str(fields.get(6) or ""),
                content=f"礼物 #{gift_id}" if gift_id else "礼物",
                gift_id=gift_id,
                count=max(1, int(fields.get(2) or 1)),
            )

        if uri == URI_VIP_ENTER:
            return self._build_event(
                "member", message_id=mid, uid=str(fields.get(0) or ""), user=str(fields.get(1) or ""), content="进入直播间"
            )

        if uri == URI_ATTENDEE:
            total = int(fields.get(0) or 0)
            return self._build_event("stats", content=f"在线 {total}", total=total)

        return None
