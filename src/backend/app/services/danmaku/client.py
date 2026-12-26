# -*- coding: utf-8 -*-
"""抖音直播间弹幕采集客户端（继承 BaseDanmakuClient）。

协议实现参考 saermart/DouyinLiveWebFetcher（AGPL-3.0）：
1. 访问 live.douyin.com 拿到 ttwid；
2. 访问直播间网页，正则解析真实 room_id 与主播昵称；
3. 用 sign.js（MiniRacer 独立 V8 子进程）对 wss 参数签名；
4. 连接 wss，按 5s 发送心跳，收到数据帧后回 ack；
5. gzip 解压 + protobuf 解析，产出统一事件字典。
"""
from __future__ import annotations

import gzip
import hashlib
import re
import time
import urllib.parse
from typing import Callable

import websocket

from app.services.danmaku.base import (
    BaseDanmakuClient,
    ERROR_STAGE_LABELS,
    RECONNECT_MAX,
    RECONNECT_MIN,
    RECONNECT_STABLE_SECONDS,
    RoomIdMissing,
    SILENCE_SECONDS,
    SessionCookieMissing,
    USER_AGENT,
)
from app.services.danmaku.proto import douyin
from app.services.danmaku.signature_worker import sign_digest

LIVE_HOST = "https://live.douyin.com/"
HOME_HOST = "https://www.douyin.com/"

ROOM_ID_RE = re.compile(r'roomId\\":\\"(\d+)\\"')
ANCHOR_INFO_RE = re.compile(
    r"anchorInfo&quot;:\{&quot;nickname&quot;:&quot;([^&]{1,40})&quot;"
)
NICKNAME_RES = (
    re.compile(r'nickname\\":\\"([^"\\]{1,40})\\"'),
    re.compile(r'"nickname"\s*:\s*"([^"]{1,40})"'),
)
_PLACEHOLDERS = {"$undefined", "undefined", "null", "None", ""}
WEB_RID_RE = re.compile(r"live\.douyin\.com/(\d{5,20})")
DIGITS_RE = re.compile(r"^\d{5,20}$")

# 心跳间隔：抖音要求 5s 一次
HEARTBEAT_SECONDS = 5

SIGN_PARAMS = (
    "live_id,aid,version_code,webcast_sdk_version,"
    "room_id,sub_room_id,sub_channel_id,did_rule,"
    "user_unique_id,device_platform,device_type,ac,"
    "identity"
).split(",")


def extract_web_rid(url: str) -> str:
    """从抖音直播间链接里取 web_rid（https://live.douyin.com/123456 的末段）。"""
    url = (url or "").strip()
    match = WEB_RID_RE.search(url)
    if match:
        return match.group(1)
    if "://" in url or url.lower().startswith("www."):
        parsed = urllib.parse.urlparse("https://" + url if url.lower().startswith("www.") else url)
        host = (parsed.hostname or "").lower()
        if host and not host.endswith("douyin.com"):
            return ""
    tail = url.rstrip("/").rsplit("/", 1)[-1]
    tail = urllib.parse.urlparse("https://x/" + tail).path.rsplit("/", 1)[-1]
    tail = tail.split("?")[0].strip()
    return tail if DIGITS_RE.match(tail) else ""


def extract_nickname(html: str) -> str:
    """从直播间网页里提取主播昵称（优先 anchorInfo，过滤模板占位值）。"""
    match = ANCHOR_INFO_RE.search(html)
    if match:
        value = match.group(1).strip()
        if value not in _PLACEHOLDERS:
            return value
    for pattern in NICKNAME_RES:
        for found in pattern.finditer(html):
            value = found.group(1).strip()
            if value and value not in _PLACEHOLDERS:
                return value
    return ""


def generate_signature(wss: str) -> str:
    """用 sign.js 计算 wss 的 signature 参数。"""
    wss_maps = {
        item.split("=")[0]: item.split("=")[-1]
        for item in urllib.parse.urlparse(wss).query.split("&")
        if "=" in item
    }
    param = ",".join(f"{key}={wss_maps.get(key, '')}" for key in SIGN_PARAMS)
    return sign_digest(hashlib.md5(param.encode()).hexdigest())


def _text(msg, *names: str) -> str:
    for name in names:
        value = getattr(msg, name, None)
        if value:
            return str(value)
    return ""


class DanmakuClient(BaseDanmakuClient):
    """单个抖音直播间的弹幕采集器。"""

    platform = "douyin"
    platform_label = "抖音直播"
    heartbeat_seconds = HEARTBEAT_SECONDS
    heartbeat_before_wait = True
    use_platform_proxy = False

    def __init__(
        self,
        web_rid: str,
        on_event: Callable[[dict], None],
        on_status: Callable[[dict], None],
        wanted_types: set[str] | None = None,
        alias: str = "",
        cookie: str = "",
    ) -> None:
        super().__init__(
            web_rid,
            on_event=on_event,
            on_status=on_status,
            wanted_types=wanted_types,
            alias=alias,
            cookie=cookie,
            url=f"https://live.douyin.com/{web_rid}",
            session_key=web_rid,
        )
        self._ping_payload = bytes(douyin.PushFrame(payload_type="hb"))
        self._expected_pong_payload = self._ping_payload
        self._signed_wss = ""

    def _reset_attempt_state(self) -> None:
        self._signed_wss = ""
        # 每次游客重连都重新取得访客凭证，避免反复使用已失效的缓存。
        if not self.cookie and self.session.cookies.get("ttwid"):
            self.session.cookies.clear()

    def _cookie_header(self) -> str:
        """wss 握手用的 Cookie：优先用用户提供的登录态，否则仅带 ttwid。"""
        if self.cookie:
            return self.cookie
        return f"ttwid={self.session.cookies.get('ttwid')}"

    def _ttwid(self) -> str:
        cached = self.session.cookies.get("ttwid")
        if cached:
            return cached
        response = self.session.get(LIVE_HOST, timeout=20)
        response.raise_for_status()
        ttwid = response.cookies.get("ttwid") or self.session.cookies.get("ttwid")
        if not ttwid:
            # 游客握手未拿到 ttwid：清空本会话 Cookie 后重取一次。
            self.session.cookies.clear()
            response = self.session.get(LIVE_HOST, timeout=20)
            response.raise_for_status()
            ttwid = response.cookies.get("ttwid") or self.session.cookies.get("ttwid")
        if not ttwid:
            raise SessionCookieMissing("未能获取 ttwid（抖音首页 Cookie 为空）")
        return ttwid

    def _resolve_room(self) -> None:
        if self.room_id:
            return
        ttwid = self._ttwid()
        if self._stop.is_set():
            return
        headers = {
            "User-Agent": USER_AGENT,
            "cookie": self.cookie or f"ttwid={ttwid}; __ac_nonce=0123407cc00a9e438deb0",
            "Referer": LIVE_HOST,
        }
        response = self.session.get(f"{LIVE_HOST}{self.web_rid}", headers=headers, timeout=20)
        response.raise_for_status()
        html = response.text
        match = ROOM_ID_RE.search(html)
        if not match:
            raise RoomIdMissing("未能从直播间页面解析出 room_id")
        if self._stop.is_set():
            return
        self.room_id = match.group(1)
        self.nickname = extract_nickname(html)
        self._emit_status()

    def _build_wss(self) -> str:
        return (
            "wss://webcast100-ws-web-lq.douyin.com/webcast/im/push/v2/?"
            "app_name=douyin_web&version_code=180800"
            "&webcast_sdk_version=1.0.14-beta.0&update_version_code=1.0.14-beta.0"
            "&compress=gzip&device_platform=web&cookie_enabled=true"
            "&screen_width=1536&screen_height=864&browser_language=zh-CN"
            "&browser_platform=Win32&browser_name=Mozilla"
            "&browser_version=5.0%20(Windows%20NT%2010.0;%20Win64;%20x64)"
            "%20AppleWebKit/537.36%20(KHTML,%20like%20Gecko)"
            "%20Chrome/126.0.0.0%20Safari/537.36"
            "&browser_online=true&tz_name=Asia/Shanghai"
            "&cursor=d-1_u-1_fh-7392091211001140287_t-1721106114633_r-1"
            f"&internal_ext=internal_src:dim|wss_push_room_id:{self.room_id}"
            "|wss_push_did:7319483754668557238|first_req_ms:1721106114541"
            "|fetch_time:1721106114633|seq:1|wss_info:0-1721106114633-0-0"
            "|wrds_v:7392094459690748497"
            "&host=https://live.douyin.com&aid=6383&live_id=1&did_rule=3"
            "&endpoint=live_pc&support_wrds=1"
            "&user_unique_id=7319483754668557238"
            "&im_path=/webcast/im/fetch/&identity=audience"
            "&need_persist_msg_count=15&insert_task_id=&live_reason="
            f"&room_id={self.room_id}&heartbeatDuration=0"
        )

    def _sign_connection(self) -> None:
        wss = self._build_wss()
        self._signed_wss = f"{wss}&signature={generate_signature(wss)}"

    def _build_ws_connection(self) -> tuple[str, dict[str, str]]:
        return self._signed_wss, {"cookie": self._cookie_header(), "user-agent": USER_AGENT}

    def _send_heartbeat(self, ws) -> None:
        ws.send(self._ping_payload, websocket.ABNF.OPCODE_PING)

    def _on_ws_message(self, ws, message) -> None:
        package = douyin.PushFrame().parse(message)
        payload = gzip.decompress(package.payload) if package.payload else b""
        if not payload:
            return
        response = douyin.Response().parse(payload)
        self._mark_frame_received(ws)

        if response.need_ack:
            try:
                ws.send(
                    douyin.PushFrame(
                        log_id=package.log_id,
                        payload_type="ack",
                        payload=response.internal_ext.encode("utf-8"),
                    ).SerializeToString(),
                    websocket.ABNF.OPCODE_BINARY,
                )
            except Exception:  # noqa: BLE001
                pass

        for msg in response.messages_list:
            if self._stop.is_set():
                break
            event = self._parse(msg.method, msg.payload, msg.msg_id)
            if event:
                self._emit_event(event)

    def _parse(self, method: str, payload: bytes, message_id=0) -> dict | None:
        """按消息类型解析，返回统一结构的事件字典。"""
        now = time.time()
        ts_ms = int(now * 1000)
        base = {
            "ts": ts_ms,
            "received_at_ms": ts_ms,
            "time": time.strftime("%H:%M:%S", time.localtime(now)),
            "message_id": str(message_id) if message_id else "",
            "platform": self.platform,
            "platform_room_id": self.room_id,
        }
        try:
            common = douyin.CommonEnvelope().parse(payload).common
        except Exception:
            common = None
        if common:
            base["platform_time_raw"] = common.create_time or None
            if not common.room_id or str(common.room_id) == self.room_id:
                base["message_id"] = base["message_id"] or (str(common.msg_id) if common.msg_id else "")
                if method == "WebcastChatMessage" and ts_ms - 86400000 <= common.create_time <= ts_ms + 5000:
                    base["platform_at_ms"] = common.create_time

        try:
            if method == "WebcastChatMessage":
                body = douyin.ChatMessage().parse(payload)
                platform_at = base.get("platform_at_ms", 0) / 1000
                if common and common.room_id and str(common.room_id) == self.room_id and 0 < platform_at <= now:
                    self._last_verified_chat_at = max(self._last_verified_chat_at, platform_at)
                return self._build_event(
                    "chat",
                    base=base,
                    uid=str(body.user.id) if body.user else "",
                    user=_text(body.user, "nick_name", "nickname"),
                    content=body.content,
                )

            if method == "WebcastGiftMessage":
                body = douyin.GiftMessage().parse(payload)
                gift = body.gift
                return self._build_event(
                    "gift",
                    base=base,
                    uid=str(body.user.id) if body.user else "",
                    user=_text(body.user, "nick_name", "nickname"),
                    content=_text(gift, "name", "describe") or f"礼物 {body.gift_id}",
                    gift_id=int(body.gift_id or 0),
                    count=int(body.repeat_count or 0) or 1,
                    combo=int(body.combo_count or 0),
                    diamond=int(getattr(gift, "diamond_count", 0) or 0),
                )

            if method == "WebcastMemberMessage":
                body = douyin.MemberMessage().parse(payload)
                return self._build_event(
                    "member",
                    base=base,
                    uid=str(body.user.id) if body.user else "",
                    user=_text(body.user, "nick_name", "nickname"),
                    content=body.action_description or "进入直播间",
                    member_count=int(body.member_count or 0),
                )

            if method == "WebcastLikeMessage":
                body = douyin.LikeMessage().parse(payload)
                return self._build_event(
                    "like",
                    base=base,
                    uid=str(body.user.id) if body.user else "",
                    user=_text(body.user, "nick_name", "nickname"),
                    content=f"点赞 ×{int(body.count or 0)}",
                    count=int(body.count or 0),
                    total=int(body.total or 0),
                )

            if method == "WebcastSocialMessage":
                body = douyin.SocialMessage().parse(payload)
                return self._build_event(
                    "social",
                    base=base,
                    uid=str(body.user.id) if body.user else "",
                    user=_text(body.user, "nick_name", "nickname"),
                    content="关注了主播" if int(body.action or 0) == 1 else "分享了直播间",
                )

            if method == "WebcastRoomUserSeqMessage":
                body = douyin.RoomUserSeqMessage().parse(payload)
                return self._build_event(
                    "stats",
                    base=base,
                    content=f"在线 {int(body.total or 0)}",
                    total=int(body.total or 0),
                    total_str=body.total_str or "",
                )

            if method == "WebcastRoomStatsMessage":
                body = douyin.RoomStatsMessage().parse(payload)
                return self._build_event(
                    "stats",
                    base=base,
                    content=body.display_long or body.display_middle or "",
                    total=int(body.total or 0),
                )

            if method == "WebcastControlMessage":
                body = douyin.ControlMessage().parse(payload)
                if int(body.status or 0) == 3:
                    self._live_state = "offline"
                    self._set_state("offline")
                    return self._build_event("control", base=base, content="主播已下播")
                return None

            if method == "WebcastFansclubMessage":
                body = douyin.FansclubMessage().parse(payload)
                return self._build_event(
                    "fansclub",
                    base=base,
                    uid=str(body.user.id) if body.user else "",
                    user=_text(body.user, "nick_name", "nickname"),
                    content=body.content or "粉丝团消息",
                )
        except Exception:  # noqa: BLE001
            return None

        return None


__all__ = [
    "ANCHOR_INFO_RE",
    "DIGITS_RE",
    "DanmakuClient",
    "ERROR_STAGE_LABELS",
    "HEARTBEAT_SECONDS",
    "HOME_HOST",
    "LIVE_HOST",
    "NICKNAME_RES",
    "RECONNECT_MAX",
    "RECONNECT_MIN",
    "RECONNECT_STABLE_SECONDS",
    "ROOM_ID_RE",
    "RoomIdMissing",
    "SIGN_PARAMS",
    "SILENCE_SECONDS",
    "SessionCookieMissing",
    "USER_AGENT",
    "WEB_RID_RE",
    "extract_nickname",
    "extract_web_rid",
    "generate_signature",
]
