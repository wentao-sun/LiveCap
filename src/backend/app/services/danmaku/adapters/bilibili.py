# -*- coding: utf-8 -*-
"""B站直播间弹幕采集适配器（WebSocket + 二进制封包 + Zlib/Brotli 解压）。"""
from __future__ import annotations

import hashlib
import json
import re
import struct
import time
import urllib.parse
import zlib
from typing import Iterator

import websocket

try:
    import brotli
except ImportError:  # pragma: no cover
    brotli = None

from app.services.danmaku.base import BaseDanmakuClient, RoomIdMissing, USER_AGENT

HEADER_STRUCT = struct.Struct(">IHHII")
OP_HEARTBEAT = 2
OP_HEARTBEAT_REPLY = 3
OP_MESSAGE = 5
OP_AUTH = 7
OP_AUTH_REPLY = 8

PROTO_JSON = 0
PROTO_HEARTBEAT = 1
PROTO_ZLIB = 2
PROTO_BROTLI = 3

# B站 WBI 签名固定重排表
_MIXIN_KEY_ENC_TAB = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
)
_WBI_FILTER_RE = re.compile(r"[!'()*]")
_COOKIE_UID_RE = re.compile(r"(?:^|;\s*)DedeUserID=(\d+)")
_COOKIE_BUVID_RE = re.compile(r"(?:^|;\s*)buvid3=([^;\s]+)")


def _merge_cookie(base: str, **kv: str) -> str:
    """合并 Cookie 键值并去重，已存在的键不被空值覆盖。"""
    jar: dict[str, str] = {}
    for part in (base or "").split(";"):
        if "=" in part:
            key, value = part.split("=", 1)
            jar[key.strip()] = value.strip()
    for key, value in kv.items():
        if value and key not in jar:
            jar[key] = value
    return "; ".join(f"{key}={value}" for key, value in jar.items())


def extract_wbi_mixin_key(img_url: str, sub_url: str) -> str:
    """从 nav 接口的 img_url / sub_url 生成 32 位 WBI mixin_key。"""
    img_key = img_url.rsplit("/", 1)[-1].split(".")[0]
    sub_key = sub_url.rsplit("/", 1)[-1].split(".")[0]
    raw = img_key + sub_key
    if len(raw) < 64:
        return ""
    return "".join(raw[i] for i in _MIXIN_KEY_ENC_TAB)[:32]


def sign_wbi_params(params: dict[str, object], mixin_key: str, *, wts: int | None = None) -> dict[str, str]:
    """为 B站 Web API 参数附加 wts 与 w_rid 签名。"""
    signed = {k: _WBI_FILTER_RE.sub("", str(v)) for k, v in params.items()}
    signed["wts"] = str(int(time.time()) if wts is None else int(wts))
    query = urllib.parse.urlencode(sorted(signed.items()))
    signed["w_rid"] = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
    return signed


def pack_frame(operation: int, body: bytes, protover: int = 1, sequence: int = 1) -> bytes:
    """按 B站 16 字节大端头封装弹幕协议帧。"""
    packet_len = HEADER_STRUCT.size + len(body)
    return HEADER_STRUCT.pack(packet_len, HEADER_STRUCT.size, protover, operation, sequence) + body


def iter_packets(data: bytes) -> Iterator[tuple[int, int, bytes]]:
    """迭代拆解 B站二进制弹幕帧，自动递归解压 Zlib(v2) 与 Brotli(v3) 复合包。"""
    offset = 0
    total = len(data)
    while offset + HEADER_STRUCT.size <= total:
        packet_len, header_len, protover, operation, _seq = HEADER_STRUCT.unpack_from(data, offset)
        if packet_len < header_len or header_len < HEADER_STRUCT.size or offset + packet_len > total:
            break
        body = data[offset + header_len : offset + packet_len]
        offset += packet_len
        if operation == OP_MESSAGE and protover == PROTO_ZLIB:
            try:
                yield from iter_packets(zlib.decompress(body))
            except zlib.error:
                continue
        elif operation == OP_MESSAGE and protover == PROTO_BROTLI:
            if brotli is None:
                continue
            try:
                yield from iter_packets(brotli.decompress(body))
            except Exception:  # noqa: BLE001
                continue
        else:
            yield operation, protover, body


class BilibiliDanmakuClient(BaseDanmakuClient):
    """B站直播间弹幕采集器。"""

    platform = "bilibili"
    platform_label = "B站直播"
    heartbeat_seconds = 30.0

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._ws_url = "wss://broadcastlv.chat.bilibili.com:443/sub"
        self._auth_token = ""
        self._buvid = ""
        self._uid = 0

    def _reset_attempt_state(self) -> None:
        self._ws_url = "wss://broadcastlv.chat.bilibili.com:443/sub"
        self._auth_token = ""
        self._buvid = ""
        self._uid = 0

    def _request_headers(self) -> dict[str, str]:
        headers = {
            "User-Agent": USER_AGENT,
            "Referer": f"https://live.bilibili.com/{self.room_code}",
            "Origin": "https://live.bilibili.com",
        }
        if self.cookie:
            headers["Cookie"] = self.cookie
        return headers

    def _parse_cookie_identity(self) -> tuple[int, str]:
        uid = 0
        buvid = ""
        if self.cookie:
            m_uid = _COOKIE_UID_RE.search(self.cookie)
            if m_uid:
                uid = int(m_uid.group(1))
            m_buvid = _COOKIE_BUVID_RE.search(self.cookie)
            if m_buvid:
                buvid = m_buvid.group(1)
        return uid, buvid

    def _get_json(self, url: str, headers: dict[str, str], *, params: dict | None = None, timeout: int = 12, raise_error: bool = False) -> dict:
        try:
            resp = self.session.get(url, params=params, headers=headers, proxies=self._http_proxies(), timeout=timeout)
            if raise_error:
                resp.raise_for_status()
            return resp.json() if resp.ok else {}
        except Exception:
            if raise_error:
                raise
            return {}

    def _resolve_room(self) -> None:
        headers = self._request_headers()

        # 1. 短号换真实房号与主播 UID
        room_data = self._get_json(
            "https://api.live.bilibili.com/room/v1/Room/get_info",
            headers, params={"room_id": self.room_code}, timeout=15, raise_error=True,
        ).get("data")
        if not isinstance(room_data, dict) or not room_data.get("room_id"):
            raise RoomIdMissing("未能获取 B站直播间真实房间号")
        self.room_id = str(room_data["room_id"])
        anchor_uid = room_data.get("uid")

        if anchor_uid and not self._stop.is_set():
            master = self._get_json("https://api.live.bilibili.com/live_user/v1/Master/info", headers, params={"uid": anchor_uid}, timeout=10)
            if uname := ((master.get("data") or {}).get("info") or {}).get("uname"):
                self.nickname = str(uname).strip()
        if self._stop.is_set():
            return

        # 2. 解析 Cookie 中的身份与 buvid3（去重合并，避免重复写入 buvid3）
        self._uid, self._buvid = self._parse_cookie_identity()
        if not self._buvid:
            spi = self._get_json("https://api.bilibili.com/x/frontend/finger/spi", headers)
            self._buvid = str((spi.get("data") or {}).get("b_3") or "")
            if self._buvid:
                self.cookie = _merge_cookie(self.cookie, buvid3=self._buvid)
                headers = {**headers, "Cookie": self.cookie}

        # 3. 带 WBI 签名请求弹幕服务器列表与认证 token
        params: dict[str, object] = {"id": self.room_id, "type": 0}
        wbi = (self._get_json("https://api.bilibili.com/x/web-interface/nav", headers).get("data") or {}).get("wbi_img") or {}
        if mixin := extract_wbi_mixin_key(wbi.get("img_url", ""), wbi.get("sub_url", "")):
            params = sign_wbi_params(params, mixin)

        dm_data = self._get_json(
            "https://api.live.bilibili.com/xlive/web-room/v1/index/getDanmuInfo",
            headers, params=params, timeout=15, raise_error=True,
        ).get("data") or {}
        self._auth_token = str(dm_data.get("token") or "")
        if not self._auth_token:
            raise RoomIdMissing("未能获取 B站弹幕认证 token（登录态或访客 Cookie 可能已失效）")
        host_list = dm_data.get("host_list") or []
        if host_list and isinstance(host_list[0], dict) and host_list[0].get("host"):
            self._ws_url = f"wss://{host_list[0]['host']}:{host_list[0].get('wss_port') or 443}/sub"
        self._emit_status()

    def _build_ws_connection(self) -> tuple[str, dict[str, str]]:
        headers = {
            "User-Agent": USER_AGENT,
            "Origin": "https://live.bilibili.com",
        }
        return self._ws_url, headers

    def _on_ws_open(self, ws) -> None:
        auth_payload = {
            "uid": self._uid,
            "roomid": int(self.room_id),
            "protover": PROTO_BROTLI if brotli is not None else PROTO_ZLIB,
            "buvid": self._buvid,
            "platform": "web",
            "type": 2,
            "key": self._auth_token,
        }
        body = json.dumps(auth_payload, separators=(",", ":")).encode("utf-8")
        ws.send(pack_frame(OP_AUTH, body, protover=1), websocket.ABNF.OPCODE_BINARY)
        self._send_heartbeat(ws)

    def _send_heartbeat(self, ws) -> None:
        ws.send(pack_frame(OP_HEARTBEAT, b"[object Object]", protover=1), websocket.ABNF.OPCODE_BINARY)

    def _on_ws_message(self, ws, message) -> None:
        if not isinstance(message, (bytes, bytearray)):
            return
        raw = bytes(message)
        has_data_frame = False
        for op, _protover, body in iter_packets(raw):
            if op == OP_HEARTBEAT_REPLY:
                self._mark_transport_alive(ws)
                if len(body) >= 4 and "stats" in self.wanted:
                    popularity = struct.unpack(">I", body[:4])[0]
                    base = self._make_base_event()
                    self._count_event("stats")
                    self._emit_event({
                        **base,
                        "type": "stats",
                        "user": "",
                        "content": f"人气 {popularity}",
                        "total": popularity,
                    })
                continue
            if op == OP_AUTH_REPLY:
                self._mark_transport_alive(ws)
                try:
                    auth_reply = json.loads(body.decode("utf-8"))
                    if int(auth_reply.get("code", 0)) != 0:
                        self._connection_error(
                            "websocket_handshake",
                            RuntimeError(f"B站弹幕认证失败 code={auth_reply.get('code')}"),
                            ws=ws,
                        )
                        ws.close()
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError):
                    pass
                continue
            if op != OP_MESSAGE:
                continue
            has_data_frame = True
            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            event = self._parse_command(payload)
            if event:
                self._emit_event(event)
        if has_data_frame:
            self._mark_frame_received(ws)

    def _parse_command(self, payload: dict) -> dict | None:
        """将 B站 JSON 命令字典转换为本项目统一弹幕事件。"""
        if not isinstance(payload, dict):
            return None
        base_cmd = str(payload.get("cmd") or "").split(":", 1)[0]

        if base_cmd == "DANMU_MSG":
            info = payload.get("info")
            if not isinstance(info, list) or len(info) < 3:
                return None
            meta = info[0] if isinstance(info[0], list) else []
            platform_ms = int(meta[4]) if len(meta) > 4 and isinstance(meta[4], (int, float)) else None
            msg_id = str(meta[9].get("ct") or "") if len(meta) > 9 and isinstance(meta[9], dict) else ""
            base = self._make_base_event(message_id=msg_id, platform_time_raw=platform_ms, accept_platform_ms=True)
            self._mark_verified_chat(base.get("platform_at_ms"))
            content = str(info[1]) if len(info) > 1 else ""
            if not content:
                return None
            user_info = info[2] if isinstance(info[2], list) else []
            return self._build_event(
                "chat",
                base=base,
                uid=str(user_info[0]) if len(user_info) > 0 else "",
                user=str(user_info[1]) if len(user_info) > 1 else "",
                content=content,
            )

        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}

        if base_cmd == "SEND_GIFT":
            gift_name = str(data.get("giftName") or f"礼物 {data.get('giftId', '')}").strip()
            return self._build_event(
                "gift",
                message_id=str(data.get("tid") or ""),
                uid=str(data.get("uid") or ""),
                user=str(data.get("uname") or ""),
                content=gift_name,
                gift_id=int(data.get("giftId") or 0),
                count=int(data.get("num") or 1),
                price=int(data.get("price") or 0),
            )

        if base_cmd in ("SUPER_CHAT_MESSAGE", "SUPER_CHAT_MESSAGE_JPN"):
            user_info = data.get("user_info") if isinstance(data.get("user_info"), dict) else {}
            price = int(data.get("price") or 0)
            text = str(data.get("message") or "").strip()
            etype = "gift" if "gift" in self.wanted else "chat"
            return self._build_event(
                etype,
                message_id=str(data.get("id") or ""),
                uid=str(data.get("uid") or ""),
                user=str(user_info.get("uname") or ""),
                content=f"[醒目留言 ¥{price}] {text}" if text else f"醒目留言 ¥{price}",
                count=1,
                price=price,
            )

        if base_cmd == "GUARD_BUY":
            return self._build_event(
                "fansclub",
                uid=str(data.get("uid") or ""),
                user=str(data.get("username") or ""),
                content=f"开通了 {data.get('gift_name') or '大航海'} ×{int(data.get('num') or 1)}",
            )

        if base_cmd == "INTERACT_WORD":
            msg_type = int(data.get("msg_type") or 1)
            if msg_type == 1:
                return self._build_event(
                    "member", uid=str(data.get("uid") or ""), user=str(data.get("uname") or ""), content="进入直播间"
                )
            if msg_type in (2, 3):
                return self._build_event(
                    "social",
                    uid=str(data.get("uid") or ""),
                    user=str(data.get("uname") or ""),
                    content="关注了主播" if msg_type == 2 else "分享了直播间",
                )
            return None

        if base_cmd == "LIKE_INFO_V3_CLICK":
            return self._build_event(
                "like",
                uid=str(data.get("uid") or ""),
                user=str(data.get("uname") or ""),
                content=str(data.get("like_text") or "为主播点赞了"),
                count=1,
            )

        if base_cmd in ("ONLINE_RANK_COUNT", "WATCHED_CHANGE"):
            total = int(data.get("count") or data.get("num") or 0)
            return self._build_event("stats", content=str(data.get("text_large") or f"在线 {total}"), total=total)

        if base_cmd == "PREPARING":
            return self._build_event("control", content="主播已下播")

        return None
