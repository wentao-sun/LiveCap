# -*- coding: utf-8 -*-
"""多平台弹幕识别、元信息与客户端路由。

支持的平台：
- 抖音直播（douyin）：live.douyin.com/<数字>
- B站直播（bilibili）：live.bilibili.com/<房间号>
- 斗鱼直播（douyu）：douyu.com/<房间号或别名>、douyu.com/topic/...?rid=<房间号>
- 虎牙直播（huya）：huya.com/<房间号或别名>
- Twitch（twitch）：twitch.tv/<频道名>
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

from app.services.danmaku.adapters.bilibili import BilibiliDanmakuClient
from app.services.danmaku.adapters.douyu import DouyuDanmakuClient
from app.services.danmaku.adapters.huya import HuyaDanmakuClient
from app.services.danmaku.adapters.twitch import TwitchDanmakuClient
from app.services.danmaku.client import extract_web_rid

_DIGITS_RE = re.compile(r"^\d{1,20}$")
_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_TWITCH_RESERVED = frozenset({
    "directory", "videos", "downloads", "jobs", "p", "settings",
    "subscriptions", "inventory", "drops", "wallet", "search", "moderator",
    "popout", "embed", "u", "turbo", "prime",
})
_DOUYU_RESERVED = frozenset({
    "directory", "g_", "cate", "member", "search", "pages", "client",
})
_HUYA_RESERVED = frozenset({
    "g", "l", "m", "search", "download", "myfollow", "video",
})


@dataclass(frozen=True)
class DanmakuTarget:
    """解析后的弹幕目标房间标识。"""

    platform: str
    platform_label: str
    room_code: str
    session_key: str


DANMAKU_PLATFORM_SPECS: tuple[dict, ...] = (
    {
        "key": "douyin",
        "label": "抖音直播",
        "supports_cookie": True,
        "cookie_hint": "抖音仅在登录态下推送「礼物」消息；游客状态下可正常采集弹幕、进场、点赞、在线人数。",
        "cookie_placeholder": "粘贴浏览器里 live.douyin.com 的 Cookie（形如 ttwid=...; sessionid=...; ...）",
        "cookie_guide": "浏览器打开 live.douyin.com 并登录 → F12「网络」面板里复制请求头 Cookie。",
        "session_field_hint": "sessionid",
        "example_url": "https://live.douyin.com/123456",
    },
    {
        "key": "bilibili",
        "label": "B站直播",
        "supports_cookie": True,
        "cookie_hint": "填写 B站登录 Cookie（含 SESSDATA、DedeUserID）可避免游客模式下弹幕用户名脱敏并降低风控概率；不填也可尝试匿名采集。",
        "cookie_placeholder": "粘贴浏览器里 live.bilibili.com 的 Cookie（形如 SESSDATA=...; DedeUserID=...; buvid3=...）",
        "cookie_guide": "浏览器打开 live.bilibili.com 并登录 → F12「网络」面板里复制任意 api.live.bilibili.com 请求头 Cookie。",
        "session_field_hint": "SESSDATA",
        "example_url": "https://live.bilibili.com/21452505",
    },
    {
        "key": "douyu",
        "label": "斗鱼直播",
        "supports_cookie": False,
        "cookie_hint": "斗鱼支持游客匿名直接采集聊天弹幕、礼物与进场消息，无需设置登录 Cookie。",
        "example_url": "https://www.douyu.com/9999",
    },
    {
        "key": "huya",
        "label": "虎牙直播",
        "supports_cookie": False,
        "cookie_hint": "虎牙支持游客匿名直接采集聊天弹幕、礼物与人气消息，无需设置登录 Cookie。",
        "example_url": "https://www.huya.com/lpl",
    },
    {
        "key": "twitch",
        "label": "Twitch",
        "supports_cookie": False,
        "cookie_hint": "Twitch 使用匿名只读 IRC 连接采集聊天与订阅通知，无需登录；如网络受限会自动复用设置中的海外代理。",
        "example_url": "https://www.twitch.tv/shroud",
    },
)

PLATFORM_SPEC_MAP: dict[str, dict] = {item["key"]: item for item in DANMAKU_PLATFORM_SPECS}
SUPPORTED_PLATFORM_LABELS = "、".join(item["label"] for item in DANMAKU_PLATFORM_SPECS)

_ADAPTER_CLASSES = {
    "bilibili": BilibiliDanmakuClient,
    "douyu": DouyuDanmakuClient,
    "huya": HuyaDanmakuClient,
    "twitch": TwitchDanmakuClient,
}


def _split_url(url: str):
    raw = (url or "").strip()
    if not raw:
        return None, [], {}
    candidate = "https://" + raw if raw.lower().startswith("www.") else raw
    if "://" not in candidate:
        return None, [], {}
    try:
        parts = urlsplit(candidate)
    except ValueError:
        return None, [], {}
    host = (parts.hostname or "").lower()
    segments = [seg for seg in parts.path.split("/") if seg]
    query = parse_qs(parts.query)
    return host, segments, query


def parse_danmaku_target(url: str) -> DanmakuTarget | None:
    """识别直播间链接是否属于当前支持的弹幕采集平台并提取房间标识。"""
    raw = (url or "").strip()
    if not raw:
        return None

    host, segments, query = _split_url(raw)

    # 1. B站直播：https://live.bilibili.com/<rid>（含 /h5/<rid>、/blanc/<rid>）
    if host in ("live.bilibili.com", "m.live.bilibili.com"):
        rid = ""
        if len(segments) >= 2 and segments[0].lower() in ("h5", "blanc") and _DIGITS_RE.match(segments[1]):
            rid = segments[1]
        elif segments and _DIGITS_RE.match(segments[0]):
            rid = segments[0]
        if rid:
            return DanmakuTarget("bilibili", "B站直播", rid, f"bilibili:{rid}")
        return None

    # 2. 斗鱼直播：https://www.douyu.com/<rid或别名> 或 topic/...?rid=<rid>
    if host in ("www.douyu.com", "douyu.com", "m.douyu.com"):
        rid = ""
        if query.get("rid") and _DIGITS_RE.match(query["rid"][0]):
            rid = query["rid"][0]
        elif segments:
            first = segments[0]
            if first.lower() == "beta" and len(segments) >= 2:
                first = segments[1]
            if first.lower() not in _DOUYU_RESERVED and _SLUG_RE.match(first):
                rid = first
        if rid:
            return DanmakuTarget("douyu", "斗鱼直播", rid, f"douyu:{rid.lower()}")
        return None

    # 3. 虎牙直播：https://www.huya.com/<rid或别名> 或 m.huya.com/<rid>
    if host in ("www.huya.com", "huya.com", "m.huya.com"):
        if segments:
            first = segments[0]
            if first.lower() not in _HUYA_RESERVED and _SLUG_RE.match(first):
                return DanmakuTarget("huya", "虎牙直播", first, f"huya:{first.lower()}")
        return None

    # 4. Twitch：https://www.twitch.tv/<channel>
    if host in ("www.twitch.tv", "twitch.tv", "m.twitch.tv"):
        if segments:
            channel = segments[0].lower()
            if channel not in _TWITCH_RESERVED and _SLUG_RE.match(channel):
                return DanmakuTarget("twitch", "Twitch", channel, f"twitch:{channel}")
        return None

    # 5. 抖音网页版（保留纯数字 session_key，确保向后兼容）
    web_rid = extract_web_rid(raw)
    if web_rid:
        return DanmakuTarget("douyin", "抖音直播", web_rid, web_rid)

    return None


def is_danmaku_supported(url: str) -> bool:
    return parse_danmaku_target(url) is not None


_RECORDING_ONLY_PLATFORMS: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("douyin.com",), "douyin_other", "抖音直播"),
    (("kuaishou.com",), "kuaishou", "快手直播"),
    (("xiaohongshu.com", "xhslink.com"), "xiaohongshu", "小红书直播"),
    (("tiktok.com",), "tiktok", "TikTok直播"),
    (("youtube.com", "youtu.be"), "youtube", "YouTube"),
    (("yy.com",), "yy", "YY直播"),
    (("acfun.cn",), "acfun", "AcFun"),
    (("weibo.com",), "weibo", "微博直播"),
    (("cc.163.com",), "netease_cc", "网易CC直播"),
    (("sooplive.",), "soop", "SOOP"),
    (("chzzk.naver.com",), "chzzk", "CHZZK"),
    ((".m3u8", ".flv"), "custom", "自定义直链"),
)


def detect_room_platform(url: str) -> tuple[str, str]:
    """返回房间链接的平台标识与中文名（优先弹幕支持平台，未命中则返回录制平台名）。"""
    target = parse_danmaku_target(url)
    if target is not None:
        return target.platform, target.platform_label
    low = (url or "").lower()
    for tokens, key, label in _RECORDING_ONLY_PLATFORMS:
        if any(token in low for token in tokens):
            return key, label
    return "other", ""


def adapter_class_for(platform: str, *, douyin_cls=None):
    """按平台返回弹幕客户端类（抖音走注入的 DanmakuClient 以兼容测试补丁）。"""
    if platform == "douyin":
        return douyin_cls
    return _ADAPTER_CLASSES.get(platform)
