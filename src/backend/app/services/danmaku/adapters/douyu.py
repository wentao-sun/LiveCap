# -*- coding: utf-8 -*-
"""斗鱼直播间弹幕采集适配器（WebSocket + 小端帧头 + STT 键值协议）。"""
from __future__ import annotations

import re
import struct
from typing import Iterator

import websocket

from app.services.danmaku.base import BaseDanmakuClient, RoomIdMissing, USER_AGENT

FRAME_HEADER = struct.Struct("<IIHBB")
MSG_TYPE_CLIENT = 689
MSG_TYPE_SERVER = 690
DOUYU_WSS_HOSTS = (
    "wss://danmuproxy.douyu.com:8506/",
    "wss://danmuproxy.douyu.com:8505/",
    "wss://danmuproxy.douyu.com:8504/",
    "wss://danmuproxy.douyu.com:8503/",
)
_DIGITS_RE = re.compile(r"^\d+$")


def stt_escape(value: object) -> str:
    """STT 转义：@ -> @A，/ -> @S。"""
    return str(value).replace("@", "@A").replace("/", "@S")


def stt_unescape(value: str) -> str:
    """STT 反转义：@S -> /，@A -> @。"""
    return value.replace("@S", "/").replace("@A", "@")


def stt_encode(fields: dict[str, object]) -> str:
    """将字典编码为斗鱼 STT 协议字符串。"""
    return "".join(f"{stt_escape(k)}@={stt_escape(v)}/" for k, v in fields.items())


def stt_decode(text: str) -> dict[str, str]:
    """解析斗鱼 STT 顶层键值对。"""
    result: dict[str, str] = {}
    for item in text.split("/"):
        if not item or "@=" not in item:
            continue
        key, value = item.split("@=", 1)
        result[stt_unescape(key)] = stt_unescape(value)
    return result


def pack_frame(body: str) -> bytes:
    """按斗鱼 12 字节小端帧头封装客户端消息（含末尾 \\x00）。"""
    payload = body.encode("utf-8") + b"\x00"
    # 协议长度 = 4B(二次长度) + 2B(类型) + 2B(保留) + payload
    frame_len = 8 + len(payload)
    return FRAME_HEADER.pack(frame_len, frame_len, MSG_TYPE_CLIENT, 0, 0) + payload


def iter_frames(data: bytes) -> Iterator[str]:
    """拆分单次 WebSocket 二进制消息内可能粘包的多条 STT 文本。"""
    offset = 0
    total = len(data)
    while offset + FRAME_HEADER.size <= total:
        len1, len2, _msg_type, _enc, _res = FRAME_HEADER.unpack_from(data, offset)
        if len1 != len2 or len1 < 9:
            break
        packet_end = offset + 4 + len1
        if packet_end > total:
            break
        body = data[offset + FRAME_HEADER.size : packet_end].rstrip(b"\x00")
        offset = packet_end
        if body:
            yield body.decode("utf-8", errors="replace")


class DouyuDanmakuClient(BaseDanmakuClient):
    """斗鱼直播间弹幕采集器（游客即可接收全量弹幕、礼物与进场消息）。"""

    platform = "douyu"
    platform_label = "斗鱼直播"
    heartbeat_seconds = 45.0

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._host_index = 0

    def _resolve_room(self) -> None:
        headers = {"User-Agent": USER_AGENT, "Referer": "https://www.douyu.com/"}
        proxies = self._http_proxies()
        resolved_id = self.room_code if _DIGITS_RE.match(self.room_code) else ""

        # 通过 betard 接口解析真实数字房间号与主播昵称（支持字母别名房间）
        try:
            resp = self.session.get(
                f"https://www.douyu.com/betard/{self.room_code}",
                headers=headers,
                proxies=proxies,
                timeout=15,
            )
            if resp.ok:
                data = resp.json()
                room = data.get("room") if isinstance(data, dict) else None
                if isinstance(room, dict):
                    if room.get("room_id"):
                        resolved_id = str(room["room_id"])
                    if room.get("nickname"):
                        self.nickname = str(room["nickname"]).strip()
        except Exception:  # noqa: BLE001
            pass

        if not resolved_id or not self.nickname:
            try:
                api_resp = self.session.get(
                    f"https://open.douyucdn.cn/api/RoomApi/room/{resolved_id or self.room_code}",
                    headers=headers,
                    proxies=proxies,
                    timeout=12,
                )
                if api_resp.ok:
                    info = (api_resp.json() or {}).get("data") or {}
                    if not resolved_id and info.get("room_id"):
                        resolved_id = str(info["room_id"])
                    if not self.nickname and info.get("owner_name"):
                        self.nickname = str(info["owner_name"]).strip()
            except Exception:  # noqa: BLE001
                pass

        if not resolved_id or not _DIGITS_RE.match(resolved_id):
            raise RoomIdMissing("未能解析斗鱼真实数字房间号")
        self.room_id = resolved_id
        self._emit_status()

    def _build_ws_connection(self) -> tuple[str, dict[str, str]]:
        ws_url = DOUYU_WSS_HOSTS[self._host_index % len(DOUYU_WSS_HOSTS)]
        self._host_index += 1
        return ws_url, {"User-Agent": USER_AGENT, "Origin": "https://www.douyu.com"}

    def _on_ws_open(self, ws) -> None:
        ws.send(pack_frame(stt_encode({"type": "loginreq", "roomid": self.room_id})), websocket.ABNF.OPCODE_BINARY)
        ws.send(
            pack_frame(stt_encode({"type": "joingroup", "rid": self.room_id, "gid": "-9999"})),
            websocket.ABNF.OPCODE_BINARY,
        )

    def _send_heartbeat(self, ws) -> None:
        ws.send(pack_frame(stt_encode({"type": "mrkl"})), websocket.ABNF.OPCODE_BINARY)

    def _on_ws_message(self, ws, message) -> None:
        if not isinstance(message, (bytes, bytearray)):
            return
        has_data = False
        for text in iter_frames(bytes(message)):
            fields = stt_decode(text)
            msg_type = fields.get("type", "")
            if msg_type in ("mrkl", "loginres"):
                self._mark_transport_alive(ws)
                continue
            has_data = True
            event = self._parse_stt(fields)
            if event:
                self._emit_event(event)
        if has_data:
            self._mark_frame_received(ws)

    def _parse_stt(self, fields: dict[str, str]) -> dict | None:
        msg_type = fields.get("type", "")
        if msg_type == "chatmsg":
            raw_cst = fields.get("cst", "")
            platform_ms = int(raw_cst) if _DIGITS_RE.match(raw_cst) else None
            base = self._make_base_event(
                message_id=fields.get("cid", ""), platform_time_raw=platform_ms, accept_platform_ms=True
            )
            self._mark_verified_chat(base.get("platform_at_ms"))
            content = fields.get("txt", "")
            if not content:
                return None
            return self._build_event("chat", base=base, uid=fields.get("uid", ""), user=fields.get("nn", ""), content=content)

        if msg_type == "dgb":
            gfid = fields.get("gfid", "")
            gfcnt = int(fields["gfcnt"]) if _DIGITS_RE.match(fields.get("gfcnt", "")) else 1
            hits = int(fields["hits"]) if _DIGITS_RE.match(fields.get("hits", "")) else 1
            return self._build_event(
                "gift",
                uid=fields.get("uid", ""),
                user=fields.get("nn", ""),
                content=f"礼物 #{gfid}" if gfid else "礼物",
                gift_id=int(gfid) if _DIGITS_RE.match(gfid) else 0,
                count=max(1, gfcnt),
                combo=max(1, hits),
            )

        if msg_type == "uenter":
            return self._build_event("member", uid=fields.get("uid", ""), user=fields.get("nn", ""), content="进入直播间")

        if msg_type in ("blab", "fansb"):
            level = fields.get("bl") or fields.get("lev") or ""
            badge = fields.get("bnn") or "粉丝牌"
            return self._build_event(
                "fansclub",
                uid=fields.get("uid", ""),
                user=fields.get("nn", ""),
                content=f"{badge} Lv.{level}" if level else badge,
            )

        if msg_type == "rss" and fields.get("ss") == "0":
            return self._build_event("control", content="主播已下播")

        return None
